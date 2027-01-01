"use strict";

(() => {
  const $ = id => document.getElementById(id);
  const SVG_NS = "http://www.w3.org/2000/svg";
  const forms = {
    router: $("router-form"),
    unpack: $("unpack-form"),
    rebuild: $("rebuild-form"),
    telnet: $("telnet-form"),
    edit: $("edit-form"),
    message: $("message-form"),
  };
  const dialogs = Object.fromEntries(Object.keys(forms).map(name => [name, $(name + "-dialog")]));
  const emptyState = {
    status: "Starting workbench…", busy: false, cancellable: false, closing: false,
    folder: null, files: [], selected: null, activity: [], output_dir: "",
    unpack: null, telnet: false, notice: "",
  };

  let state = emptyState;
  let bridge = null;
  let started = false;
  let available = false;
  let command = false;
  let revision = 0;
  let polling = false;
  let timer = null;
  let activeDialog = null;
  let previousFocus = null;
  let taskFileId = null;
  let menuOpen = false;
  let activityOpen = false;
  let resultsKey = "";
  let activityKey = "";
  let lastNotice = "";
  let scope = "full";
  let reportPrefs = {full: true, web: false};
  let preview = null;
  let previewVersion = 0;
  let matches = [];
  let matchIndex = -1;
  let matchesCapped = false;
  let sections = [];
  window.__zteReady = false;

  function svg(name, className = "icon") {
    const node = document.createElementNS(SVG_NS, "svg");
    node.setAttribute("class", className);
    node.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(SVG_NS, "use");
    use.setAttribute("href", "#i-" + name);
    node.append(use);
    return node;
  }

  function setText(node, value) {
    const next = value == null ? "" : String(value);
    if (node.textContent !== next) node.textContent = next;
  }

  function selectedFile() {
    return state.files.find(file => file.id === state.selected) || null;
  }

  function setMenu(open) {
    menuOpen = Boolean(open) && !state.busy && !command && !state.closing;
    $("new-source").setAttribute("aria-expanded", String(menuOpen));
    $("source-menu").hidden = !menuOpen;
  }

  function setActivity(open) {
    activityOpen = Boolean(open);
    $("activity-panel").hidden = !activityOpen;
    $("activity-toggle").setAttribute("aria-expanded", String(activityOpen));
    $("activity-chevron").setAttribute("href", activityOpen ? "#i-chevron-down" : "#i-chevron-up");
    if (activityOpen) $("activity-list").scrollTop = $("activity-list").scrollHeight;
  }

  function setFormError(name, message) {
    const form = forms[name];
    const error = form && form.querySelector(".form-error");
    if (!error) return;
    setText(error, message || "");
    error.hidden = !message;
  }

  function showMessage(message) {
    if (activeDialog && activeDialog !== "message") {
      setFormError(activeDialog, message);
      return;
    }
    setText($("message-text"), message || "The operation could not be completed.");
    if (!dialogs.message.open) showDialog("message");
  }

  function fields(form) {
    return Object.fromEntries(Array.from(form.elements)
      .filter(field => field.name && (field.type !== "radio" || field.checked))
      .map(field => [field.name, field.type === "checkbox" ? field.checked : field.value]));
  }

  function clearPasswords(form) {
    for (const field of form.querySelectorAll('input[type="password"]')) field.value = "";
  }

  function showDialog(name, focusField = "") {
    if (activeDialog && activeDialog !== name) closeDialog(activeDialog, false);
    if (dialogs[name].open) return;
    setMenu(false);
    previousFocus = document.activeElement;
    activeDialog = name;
    setFormError(name, "");
    dialogs[name].showModal();
    const target = focusField ? forms[name].elements.namedItem(focusField) : null;
    if (target && !target.disabled) target.focus();
    updateControls();
  }

  function closeDialog(name, restoreFocus = true) {
    if (!dialogs[name].open) return;
    clearPasswords(forms[name]);
    setFormError(name, "");
    dialogs[name].close();
    if (activeDialog === name) activeDialog = null;
    if (name === "rebuild" || name === "edit") taskFileId = null;
    const target = previousFocus;
    previousFocus = null;
    if (restoreFocus && target && target.isConnected && !target.disabled) target.focus();
  }

  function canWork() {
    return available && !state.busy && !state.closing && !command;
  }

  function updateControls() {
    const blocked = !canWork();
    $("new-source").disabled = blocked;
    if (blocked && menuOpen) setMenu(false);
    for (const item of document.querySelectorAll("[data-action]")) {
      const action = item.dataset.action;
      if (action === "toggle-activity") continue;
      if (action === "cancel-export") {
        item.disabled = command || !state.cancellable || state.closing;
        continue;
      }
      item.disabled = blocked;
    }
    for (const item of $("result-list").querySelectorAll("button")) item.disabled = blocked;
    for (const [name, form] of Object.entries(forms)) {
      if (!dialogs[name].open) continue;
      const isTelnet = name === "telnet";
      const isMessage = name === "message";
      const disable = !isMessage && (command || !available || state.closing || (state.busy && !isTelnet));
      for (const button of form.querySelectorAll("button")) button.disabled = disable;
    }
    $("cancel-export").hidden = !state.cancellable;
    const indicator = $("status-indicator");
    indicator.className = "status-indicator " + (state.busy || command ? "busy" : available ? "ready" : "error");
  }

  async function perform(method, args = [], options = {}) {
    if (!available || command || state.closing) return null;
    if (state.busy && !options.allowBusy) return null;
    command = true;
    revision += 1;
    updateControls();
    let result = null;
    try {
      const callable = bridge[method];
      if (typeof callable !== "function") throw new Error("Missing workbench action");
      result = await callable(...args);
      if (result && result.ok) {
        if (options.onSuccess) options.onSuccess(result);
      } else {
        const message = (result && typeof result.error === "string" && result.error) || "The operation could not be completed.";
        if (options.onError) options.onError(message);
        else showMessage(message);
      }
    } catch (_) {
      // Exceptions may contain bridge details or form values; never display them.
      const message = "Could not complete the desktop operation. Try again.";
      if (options.onError) options.onError(message);
      else showMessage(message);
    } finally {
      command = false;
      revision += 1;
      await pollState();
      updateControls();
    }
    return result;
  }

  function pollSoon(delay) {
    clearTimeout(timer);
    timer = setTimeout(pollState, delay);
  }

  async function pollState() {
    if (!bridge || polling || command) {
      pollSoon(180);
      return;
    }
    polling = true;
    const startRevision = revision;
    try {
      const next = await bridge.state();
      if (startRevision !== revision || command) return;
      if (!next || !next.ok) throw new Error("Invalid desktop state");
      available = true;
      renderState(next);
      window.__zteReady = true;
    } catch (_) {
      if (startRevision !== revision || command) return;
      available = false;
      setText($("status-text"), "Connecting to the desktop service…");
      $("status-text").title = $("status-text").textContent;
      updateControls();
    } finally {
      polling = false;
      pollSoon(available ? (state.busy ? 180 : 320) : 850);
    }
  }

  function resultIcon(file) {
    switch (file.name.toLowerCase()) {
      case "webcfg_dbase.xml": return "code";
      case "webcfg_creds.txt": return "key";
      case "telnet_show2.txt": return "device";
      case "telnet_dbase.xml": return "database";
      case "telnet_creds.txt": return "terminal";
      default: return file.kind === "xml" ? "code" : file.kind === "backup" ? "archive" : "file";
    }
  }

  function renderResults() {
    const key = JSON.stringify([state.folder, state.files, state.selected]);
    if (key === resultsKey) return;
    resultsKey = key;
    const list = $("result-list");
    const oldFocus = document.activeElement && document.activeElement.dataset.fileId;
    const scrollTop = list.scrollTop;
    list.replaceChildren();
    setText($("results-count"), String(state.files.length));
    if (!state.files.length) {
      const text = document.createElement("p");
      text.className = "result-list-empty";
      setText(text, "No export files found.");
      list.append(text);
    }
    for (const file of state.files) {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "result-item";
      item.dataset.fileId = file.id;
      item.title = file.name + " · " + file.description;
      item.setAttribute("aria-pressed", String(file.id === state.selected));
      const icon = document.createElement("span");
      icon.className = "result-icon";
      icon.append(svg(resultIcon(file)));
      const text = document.createElement("span");
      text.className = "result-text";
      const label = document.createElement("strong");
      setText(label, file.label || file.name);
      const size = document.createElement("small");
      setText(size, file.size);
      text.append(label, size);
      item.append(icon, text);
      list.append(item);
      if (oldFocus === file.id) item.focus({preventScroll: true});
    }
    list.scrollTop = scrollTop;
  }

  function updateSelected() {
    const file = selectedFile();
    $("file-heading").hidden = !file;
    $("edit-xml").hidden = !file || !file.rebuildable;
    $("build-backup").hidden = !file || !file.rebuildable;
    $("hide-preview").hidden = !preview;
    if (file) {
      setText($("selected-label"), file.label || file.name);
      const meta = [file.name, file.size].filter(Boolean).join(" · ");
      setText($("selected-meta"), meta);
      $("selected-meta").title = [meta, file.description].filter(Boolean).join("\n");
    } else {
      setText($("selected-label"), "");
      setText($("selected-meta"), "");
    }
    if (!preview) renderPlaceholder(file);
  }

  function renderPlaceholder(file) {
    $("preview-panel").hidden = true;
    $("preview-placeholder").hidden = false;
    $("hide-preview").hidden = true;
    const reveal = $("reveal-preview");
    const glyph = $("placeholder-icon");
    if (!file) {
      setText($("placeholder-title"), state.files.length ? "Select a result" : "No results in this folder");
      setText($("placeholder-text"), state.files.length ? "Choose a configuration file from the results." : "Open a backup or connect to a router to get started.");
      glyph.setAttribute("href", "#i-folder");
      reveal.hidden = true;
    } else if (file.kind === "backup") {
      setText($("placeholder-title"), "Encrypted WEB backup");
      setText($("placeholder-text"), "This binary file is ready to restore through the router’s WEB interface.");
      glyph.setAttribute("href", "#i-archive");
      reveal.hidden = true;
    } else {
      setText($("placeholder-title"), "Contents hidden");
      setText($("placeholder-text"), "This file may contain passwords or unique device identifiers.");
      glyph.setAttribute("href", "#i-lock");
      reveal.hidden = false;
    }
  }

  function renderActivity() {
    const key = JSON.stringify(state.activity);
    if (key === activityKey) return;
    activityKey = key;
    const list = $("activity-list");
    const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 16;
    list.replaceChildren();
    const entries = state.activity.length ? state.activity : ["No activity yet."];
    for (const entry of entries) {
      const li = document.createElement("li");
      setText(li, entry);
      list.append(li);
    }
    if (atBottom) list.scrollTop = list.scrollHeight;
  }

  function renderState(next) {
    next = {...emptyState, ...next};
    if (!Array.isArray(next.files)) next.files = [];
    if (!Array.isArray(next.activity)) next.activity = [];
    const fileChanged = state.folder !== next.folder || state.selected !== next.selected;
    const becameBusy = !state.busy && next.busy;
    const currentPreviewFile = preview && next.files.find(item => item.id === preview.id);
    state = next;
    if (fileChanged || becameBusy || state.closing || (preview && !currentPreviewFile)) clearPreview();
    const inWorkspace = Boolean(state.folder);
    $("home-view").hidden = inWorkspace;
    $("workspace-view").hidden = !inWorkspace;
    $("source-popover").hidden = !inWorkspace;
    if (inWorkspace) {
      const path = String(state.folder);
      const parts = path.split(/[\\/]/).filter(Boolean);
      setText($("folder-name"), parts.at(-1) || path);
      setText($("folder-path"), path);
      $("folder-path").title = path;
      renderResults();
      updateSelected();
    }
    setText($("status-text"), state.status || "Ready");
    $("status-text").title = $("status-text").textContent;
    renderActivity();

    if (state.closing) {
      if (activeDialog) closeDialog(activeDialog, false);
      setMenu(false);
    } else if (state.telnet) {
      if (!dialogs.telnet.open) {
        forms.telnet.reset();
        showDialog("telnet", "username");
      }
    } else {
      if (dialogs.telnet.open) closeDialog("telnet");
      if (state.unpack && !state.busy) {
        if (!dialogs.unpack.open && !activeDialog) openUnpack(state.unpack);
      } else if (dialogs.unpack.open && !command) closeDialog("unpack");
    }
    if (state.notice && state.notice !== lastNotice) {
      setActivity(true);
      if (dialogs.unpack.open) setFormError("unpack", state.notice);
    }
    lastNotice = state.notice || "";
    updateControls();
  }

  function clearPreview() {
    previewVersion += 1;
    preview = null;
    matches = [];
    matchIndex = -1;
    matchesCapped = false;
    sections = [];
    $("preview-text").replaceChildren();
    $("find-input").value = "";
    setText($("find-count"), "");
    $("find-prev").disabled = true;
    $("find-next").disabled = true;
    $("report-sections").replaceChildren();
    $("report-sections").hidden = true;
    $("preview-note").hidden = true;
    $("preview-scroll").scrollTop = 0;
    $("preview-scroll").scrollLeft = 0;
    renderPlaceholder(selectedFile());
  }

  function textFragment(text, kind) {
    const fragment = document.createDocumentFragment();
    if (kind !== "xml" || text.length > 120000) {
      fragment.append(document.createTextNode(text));
      return fragment;
    }
    const token = /<!--[^]*?-->|<\?[^]*?\?>|<\/?[^<>\n]*>/g;
    let last = 0;
    let count = 0;
    for (const match of text.matchAll(token)) {
      if (++count > 3000) break;
      fragment.append(document.createTextNode(text.slice(last, match.index)));
      const node = document.createElement("span");
      node.className = match[0].startsWith("<!--") ? "xml-comment" : "xml-tag";
      if (node.className === "xml-tag") {
        let attrLast = 0;
        for (const attr of match[0].matchAll(/"[^"]*"|'[^']*'/g)) {
          node.append(document.createTextNode(match[0].slice(attrLast, attr.index)));
          const value = document.createElement("span");
          value.className = "xml-string";
          setText(value, attr[0]);
          node.append(value);
          attrLast = attr.index + attr[0].length;
        }
        node.append(document.createTextNode(match[0].slice(attrLast)));
      } else {
        setText(node, match[0]);
      }
      fragment.append(node);
      last = match.index + match[0].length;
    }
    fragment.append(document.createTextNode(text.slice(last)));
    return fragment;
  }

  function renderMarked(start, length) {
    if (!preview) return;
    const text = preview.text;
    const node = $("preview-text");
    const mark = document.createElement("mark");
    setText(mark, text.slice(start, start + length));
    node.replaceChildren(
      document.createTextNode(text.slice(0, start)),
      mark,
      document.createTextNode(text.slice(start + length))
    );
    mark.scrollIntoView({block: "center", inline: "nearest"});
  }

  function populateSections() {
    const select = $("report-sections");
    select.replaceChildren();
    sections = [];
    if (!preview || preview.kind !== "report") {
      select.hidden = true;
      return;
    }
    const first = document.createElement("option");
    first.value = "";
    setText(first, "Report sections");
    select.append(first);
    const seen = new Set();
    for (const match of preview.text.matchAll(/^=== ([^\n]{1,80}) ===$/gm)) {
      if (seen.has(match[1])) continue;
      seen.add(match[1]);
      sections.push({start: match.index, length: match[0].length});
      const option = document.createElement("option");
      option.value = String(sections.length - 1);
      setText(option, match[1]);
      select.append(option);
      if (sections.length >= 40) break;
    }
    select.hidden = sections.length === 0;
  }

  function showPreview(file, result) {
    if (typeof result.text !== "string") {
      showMessage("The desktop service returned an invalid preview.");
      return;
    }
    preview = {id: file.id, kind: file.kind, text: result.text, truncated: Boolean(result.truncated)};
    $("preview-placeholder").hidden = true;
    $("preview-panel").hidden = false;
    $("hide-preview").hidden = false;
    $("preview-text").replaceChildren(textFragment(preview.text, preview.kind));
    $("preview-note").hidden = !preview.truncated;
    $("preview-scroll").scrollTop = 0;
    $("preview-scroll").scrollLeft = 0;
    populateSections();
  }

  function findMatches() {
    if (!preview) return;
    const query = $("find-input").value;
    matches = [];
    matchIndex = -1;
    matchesCapped = false;
    $("report-sections").value = "";
    if (!query) {
      $("preview-text").replaceChildren(textFragment(preview.text, preview.kind));
      setText($("find-count"), "");
      $("find-prev").disabled = $("find-next").disabled = true;
      return;
    }
    // Literal, case-insensitive search; no user-controlled regular expressions.
    const escaped = query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const expression = new RegExp(escaped, "gi");
    for (const match of preview.text.matchAll(expression)) {
      if (matches.length >= 10000) {
        matchesCapped = true;
        break;
      }
      matches.push({start: match.index, length: match[0].length});
    }
    $("find-prev").disabled = $("find-next").disabled = !matches.length;
    if (matches.length) {
      matchIndex = 0;
      jumpMatch();
    } else {
      setText($("find-count"), "No matches");
      $("preview-text").replaceChildren(textFragment(preview.text, preview.kind));
    }
  }

  function jumpMatch(delta = 0) {
    if (!matches.length || !preview) return;
    matchIndex = (matchIndex + delta + matches.length) % matches.length;
    const item = matches[matchIndex];
    setText($("find-count"), (matchIndex + 1) + " / " + matches.length + (matchesCapped ? "+" : ""));
    renderMarked(item.start, item.length);
  }

  function openRouter() {
    if (!canWork()) return;
    const form = forms.router;
    form.reset();
    form.elements.output_dir.value = state.output_dir || "";
    reportPrefs = {full: true, web: false};
    scope = "full";
    form.elements.report.checked = true;
    form.elements.authorized.checked = false;
    form.elements.keep_telnet.checked = false;
    $("advanced-options").open = false;
    updateScope(false);
    showDialog("router", "password");
  }

  function updateScope(keepPreference = true) {
    const form = forms.router;
    const next = form.elements.scope.value;
    if (keepPreference && next !== scope) reportPrefs[scope] = form.elements.report.checked;
    scope = next === "web" ? "web" : "full";
    const full = scope === "full";
    form.elements.authorized.checked = false;
    form.elements.keep_telnet.checked = false;
    form.elements.authorized.disabled = !full;
    form.elements.keep_telnet.disabled = !full;
    form.elements.report.checked = reportPrefs[scope];
    $("authorization-row").hidden = !full;
    $("advanced-options").hidden = !full;
    $("advanced-options").open = false;
    setText($("scope-hint"), full
      ? "The full export can use administrator credentials from your backup. Temporary Telnet is closed by default."
      : "Export only the WEB settings accessible with the supplied login.");
  }

  function openUnpack(info) {
    const form = forms.unpack;
    form.reset();
    const web = info.kind === "web";
    setText($("unpack-title"), web ? "Decrypt WEB backup" : "Decrypt native database");
    setText($("unpack-name"), info.name);
    $("unpack-web").hidden = !web;
    $("unpack-report").hidden = !web;
    $("unpack-serial-row").hidden = web;
    $("unpack-mac-row").hidden = web;
    form.elements.password.required = web;
    form.elements.password.disabled = !web;
    form.elements.report.disabled = !web;
    form.elements.serial.required = !web;
    form.elements.serial.disabled = web;
    form.elements.mac1.required = !web;
    form.elements.mac1.disabled = web;
    form.elements.serial.value = info.serial || "";
    form.elements.mac1.value = info.mac1 || "";
    form.elements.output_dir.value = info.output_dir || state.output_dir || "";
    showDialog("unpack", web ? "password" : "serial");
    if (state.notice) setFormError("unpack", state.notice);
  }

  function openRebuild() {
    const file = selectedFile();
    if (!canWork() || !file || !file.rebuildable) return;
    clearPreview();
    void perform("rebuild_info", [file.id], {
      onSuccess(info) {
        taskFileId = file.id;
        forms.rebuild.reset();
        setText($("rebuild-name"), info.name || file.name);
        forms.rebuild.elements.serial.value = info.serial || "";
        forms.rebuild.elements.output_dir.value = info.output_dir || state.output_dir || "";
        showDialog("rebuild", "password");
      }
    });
  }

  function openEdit() {
    const file = selectedFile();
    if (!canWork() || !file || !file.rebuildable) return;
    clearPreview();
    taskFileId = file.id;
    setText($("edit-name"), file.name);
    showDialog("edit");
  }

  function dismiss(name) {
    if (command && name !== "message") return;
    if (name === "unpack") {
      void perform("dismiss_unpack", [], {onSuccess: () => closeDialog(name), onError: message => setFormError(name, message)});
    } else if (name === "telnet") {
      void perform("answer_telnet", [null], {allowBusy: true, onSuccess: () => closeDialog(name), onError: message => setFormError(name, message)});
    } else closeDialog(name);
  }

  async function submit(name) {
    const form = forms[name];
    if (name === "message") {
      closeDialog(name);
      return;
    }
    setFormError(name, "");
    if (command || state.closing) return;
    const values = fields(form);
    const options = {
      onSuccess: () => closeDialog(name),
      onError: message => {
        // Keep non-secret form fields so the user can correct the request.
        clearPasswords(form);
        setFormError(name, message);
      },
    };
    if (name === "router") {
      await perform("connect", [{
        host: values.host, username: values.username, password: values.password,
        output_dir: values.output_dir, full: values.scope === "full", report: values.report,
        keep_telnet: values.scope === "full" && values.keep_telnet,
        authorized: values.scope === "full" && values.authorized,
      }], options);
    } else if (name === "unpack") {
      await perform("unpack", [{
        password: values.password || "", serial: values.serial || "", mac1: values.mac1 || "",
        output_dir: values.output_dir, report: Boolean(values.report && !form.elements.report.disabled),
      }], options);
    } else if (name === "rebuild") {
      await perform("rebuild", [taskFileId, values], options);
    } else if (name === "telnet") {
      await perform("answer_telnet", [values], {...options, allowBusy: true});
    } else if (name === "edit") {
      await perform("edit_xml", [taskFileId], options);
    }
    // Never retain submitted passwords in a long-lived JS object.
    for (const key of ["password", "confirmation"]) {
      if (key in values) values[key] = "";
    }
  }

  const actions = {
    connect: openRouter,
    "browse-file": () => {
      clearPreview();
      void perform("browse_file");
    },
    "browse-folder": () => {
      clearPreview();
      void perform("browse_folder");
    },
    "open-location": () => void perform("open_folder"),
    refresh: () => {
      clearPreview();
      void perform("refresh");
    },
    "hide-preview": clearPreview,
    "reveal-preview": () => {
      const file = selectedFile();
      if (!file || preview || !canWork() || file.kind === "backup") return;
      const version = previewVersion;
      void perform("preview", [file.id], {
        onSuccess(result) {
          if (previewVersion === version && state.selected === file.id) showPreview(file, result);
        }
      });
    },
    "edit-xml": openEdit,
    "build-backup": openRebuild,
    "toggle-activity": () => setActivity(!activityOpen),
    "cancel-export": () => void perform("cancel", [], {allowBusy: true}),
  };

  document.addEventListener("click", event => {
    const target = event.target.closest("button");
    if (!target || target.disabled) return;
    if (target.dataset.action) {
      const action = target.dataset.action;
      if (menuOpen) setMenu(false);
      if (actions[action]) actions[action]();
    } else if (target.dataset.fileId) {
      const id = target.dataset.fileId;
      if (id !== state.selected && canWork()) {
        clearPreview();
        void perform("select", [id]);
      }
    } else if (target.dataset.close) {
      dismiss(target.dataset.close);
    } else if (target.hasAttribute("data-browse")) {
      const form = target.closest("form");
      const field = form.elements.output_dir;
      const name = activeDialog;
      void perform("browse_output", [field.value], {
        onSuccess(result) {
          if (result.path && dialogs[name].open) field.value = result.path;
        },
        onError(message) { setFormError(name, message); },
      });
    }
  });
  document.addEventListener("pointerdown", event => {
    if (menuOpen && !$("source-popover").contains(event.target)) setMenu(false);
  });
  $("new-source").addEventListener("click", () => {
    setMenu(!menuOpen);
    if (menuOpen) $("source-menu").querySelector("button").focus();
  });
  $("source-menu").addEventListener("keydown", event => {
    const buttons = Array.from($("source-menu").querySelectorAll("button"));
    if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
    event.preventDefault();
    const idx = buttons.indexOf(document.activeElement);
    buttons[(idx + (event.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length].focus();
  });
  $("result-list").addEventListener("keydown", event => {
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
    const buttons = Array.from($("result-list").querySelectorAll("button:not(:disabled)"));
    if (!buttons.length) return;
    event.preventDefault();
    const index = buttons.indexOf(document.activeElement);
    const next = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1
      : Math.max(0, Math.min(buttons.length - 1, index + (event.key === "ArrowDown" ? 1 : -1)));
    buttons[next].focus();
  });
  for (const [name, form] of Object.entries(forms)) {
    form.addEventListener("submit", event => {
      event.preventDefault();
      void submit(name);
    });
    dialogs[name].addEventListener("cancel", event => {
      event.preventDefault();
      dismiss(name);
    });
    dialogs[name].addEventListener("close", () => clearPasswords(form));
  }
  forms.router.addEventListener("change", event => {
    if (event.target.name === "scope") updateScope();
  });
  forms.router.elements.host.addEventListener("input", () => { forms.router.elements.authorized.checked = false; });
  $("find-input").addEventListener("input", findMatches);
  $("find-input").addEventListener("keydown", event => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    jumpMatch(event.shiftKey ? -1 : 1);
  });
  $("find-prev").addEventListener("click", () => jumpMatch(-1));
  $("find-next").addEventListener("click", () => jumpMatch(1));
  $("report-sections").addEventListener("change", () => {
    const val = $("report-sections").value;
    if (val === "") return;
    const section = sections[Number(val)];
    if (!section || !preview) return;
    $("find-input").value = "";
    matches = [];
    matchIndex = -1;
    setText($("find-count"), "");
    $("find-prev").disabled = $("find-next").disabled = true;
    renderMarked(section.start, section.length);
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && menuOpen) {
      setMenu(false);
      $("new-source").focus();
      event.preventDefault();
      return;
    }
    if (activeDialog || !canWork() || !(event.ctrlKey || event.metaKey)) return;
    const key = event.key.toLowerCase();
    if (key === "n") {
      event.preventDefault();
      openRouter();
    } else if (key === "o") {
      event.preventDefault();
      if (event.shiftKey) actions["browse-folder"]();
      else actions["browse-file"]();
    } else if (key === "f" && preview) {
      event.preventDefault();
      $("find-input").focus();
      $("find-input").select();
    }
  });
  // Prevent a dropped file from navigating away from the trusted local page.
  document.addEventListener("dragover", event => event.preventDefault());
  document.addEventListener("drop", event => event.preventDefault());
  window.addEventListener("beforeunload", () => {
    clearPreview();
    for (const form of Object.values(forms)) clearPasswords(form);
  });

  function boot() {
    if (started || !window.pywebview || !window.pywebview.api) return;
    bridge = window.pywebview.api;
    started = true;
    void pollState();
  }
  updateControls();
  setText($("status-text"), "Starting workbench…");
  window.addEventListener("pywebviewready", boot);
  boot();
})();
