/**
 * Chat client with streaming for AI Psychologist.
 * History is persisted server-side (ChatMessage model).
 * Handles <think>...</think> blocks as collapsible sections.
 */
(function () {
  var messagesDiv = document.getElementById('chat-messages');
  var inputEl = document.getElementById('chat-input');
  var sendBtn = document.getElementById('chat-send-btn');
  var statusEl = document.getElementById('chat-status');
  var thinkingToggle = document.getElementById('chat-thinking-toggle');

  var contextBarFill = document.getElementById('context-bar-fill');
  var contextBarLabel = document.getElementById('context-bar-label');
  var isStreaming = false;
  var thinkOpenState = new WeakMap();
  // If user scrolled up to read, we stop auto-scrolling during generation
  var pinnedToBottom = true;

  // Scroll to bottom on load
  messagesDiv.scrollTop = messagesDiv.scrollHeight;

  // Track whether user has scrolled away from the bottom
  messagesDiv.addEventListener('scroll', function () {
    var distanceFromBottom = messagesDiv.scrollHeight - messagesDiv.scrollTop - messagesDiv.clientHeight;
    pinnedToBottom = distanceFromBottom <= 80;
  });

  // Restore draft from localStorage (unless pre-filled by deep-mind handoff)
  if (!inputEl.value.trim()) {
    try {
      var draft = localStorage.getItem('assistant_draft');
      if (draft) {
        inputEl.value = draft;
      }
    } catch (e) {}
  }
  if (inputEl.value.trim()) {
    inputEl.focus();
    inputEl.setSelectionRange(inputEl.value.length, inputEl.value.length);
  }

  // Auto-save draft on input
  inputEl.addEventListener('input', function () {
    try { localStorage.setItem('assistant_draft', inputEl.value); } catch (e) {}
  });

  // Process existing assistant messages (render think blocks + markdown)
  var existingMsgs = messagesDiv.querySelectorAll('.chat-bubble-assistant');
  for (var i = 0; i < existingMsgs.length; i++) {
    var raw = existingMsgs[i].textContent;
    renderAssistantMessage(existingMsgs[i], raw);
  }

  messagesDiv.addEventListener('toggle', function (e) {
    var target = e.target;
    if (!target || !target.classList || !target.classList.contains('think-block')) {
      return;
    }
    var container = target.closest('.chat-bubble-assistant');
    if (!container) return;
    var state = getThinkState(container);
    var index = target.getAttribute('data-think-index');
    if (index === null) return;
    state[index] = target.open;
  }, true);

  sendBtn.addEventListener('click', sendMessage);
  inputEl.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  });

  initThinkingToggle();

  // Context bar update
  function updateContextBar(pct) {
    contextBarFill.style.width = pct + '%';
    contextBarLabel.textContent = pct + '%';
    contextBarFill.classList.remove('ctx-warning', 'ctx-danger');
    if (pct >= 85) {
      contextBarFill.classList.add('ctx-danger');
    } else if (pct >= 65) {
      contextBarFill.classList.add('ctx-warning');
    }
    try { localStorage.setItem('assistant_ctx_pct', pct); } catch (e) {}
  }

  // Fetch actual context usage from server
  function fetchContextUsage() {
    fetch('/assistant/context-usage')
      .then(function (r) { return r.json(); })
      .then(function (data) { if (data.pct != null) updateContextBar(data.pct); })
      .catch(function () {});
  }
  fetchContextUsage();

  // Toolbar buttons
  document.getElementById('btn-compress').addEventListener('click', function () {
    fetch('/assistant/compress-chat', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var I18N = window.CHAT_I18N || {};
        if (data.removed > 0) {
          var tpl = I18N.deleteMessages || 'Deleted {n} messages';
          statusEl.textContent = tpl.replace('{n}', data.removed);
          setTimeout(function () { location.reload(); }, 1000);
        } else {
          statusEl.textContent = I18N.contextMinimal || 'Context already minimal';
          setTimeout(function () { statusEl.textContent = ''; }, 2000);
        }
        fetchContextUsage();
      });
  });

  document.getElementById('btn-clear-chat').addEventListener('click', function () {
    var I18N = window.CHAT_I18N || {};
    if (!confirm(I18N.clearConfirm || 'Clear all chat history?')) return;
    fetch('/assistant/clear-chat', { method: 'POST' })
      .then(function () {
        updateContextBar(0);
        location.reload();
      });
  });

  document.getElementById('btn-sync').addEventListener('click', function () {
    var I18N = window.CHAT_I18N || {};
    // "Update AI data": force summaries + people + activities for pending entries.
    fetch('/assistant/process-pending', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.status === 'started') {
          statusEl.textContent = I18N.syncStarting || 'Sync: starting...';
          pollSyncStatus();
        } else {
          statusEl.textContent = data.message || I18N.syncUnavailable || 'Sync unavailable';
          setTimeout(function () { loadStatus(); }, 2000);
        }
      })
      .catch(function () {
        statusEl.textContent = I18N.syncFailed || 'Sync: request error';
      });
  });

  document.getElementById('btn-reindex').addEventListener('click', function () {
    var I18N = window.CHAT_I18N || {};
    if (!confirm(I18N.reindexConfirm || 'Full reindex of all entries? This will take time.')) return;
    fetch('/assistant/reindex', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        statusEl.textContent = data.message || I18N.reindexing || 'Reindexing...';
        pollStatus();
      });
  });

  document.getElementById('btn-reset-profile').addEventListener('click', function () {
    var I18N = window.CHAT_I18N || {};
    if (!confirm(I18N.rebuildConfirm || 'Rebuild the psychological profile?')) return;
    fetch('/assistant/reset-profile', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        statusEl.textContent = data.message || I18N.rebuilding || 'Rebuilding profile...';
        setTimeout(function () { loadStatus(); }, 10000);
      });
  });

  var llmReady = false;
  loadStatus();
  warmupModel();
  // The load starts a beat after warmupModel() fires; re-poll a few times so
  // the "preparing/loading model (%)" progress reliably shows up (loadStatus
  // then keeps polling itself while llm_loading is true).
  setTimeout(loadStatus, 800);
  setTimeout(loadStatus, 2500);

  function formatLoadingStage(stage, progress) {
    var I18N = window.CHAT_I18N || {};
    function tpl(s, pct) { return (s || '').replace('{pct}', pct); }
    if (!stage) return I18N.loadingModel || 'loading model...';
    if (stage === 'warming') return tpl(I18N.warmingModel, progress) || ('preparing AI model (' + progress + '%)');
    if (stage === 'importing') return I18N.importingLibs || 'importing libraries...';
    if (stage === 'detecting') return I18N.detectingHw || 'detecting hardware...';
    if (stage.startsWith('gpu:')) return tpl(I18N.loadingGpu, progress) || ('loading on GPU (' + progress + '%)');
    if (stage.startsWith('cpu:')) return tpl(I18N.loadingCpu, progress) || ('loading on CPU (' + progress + '%)');
    return (I18N.loadingModel || 'loading model') + ' (' + progress + '%)';
  }

  function formatReindexStatus(reindex) {
    if (!reindex) return '';
    if (!reindex.running && !reindex.phase) return '';
    // The server keeps the last phase until the app restarts; "reindex done"
    // is said once by pollStatus and then is no longer news.
    if (!reindex.running && reindex.phase === 'done') return '';
    var phase = reindex.phase || 'reindex';
    var label = phase.replace(/_/g, ' ');
    var current = reindex.current || 0;
    var total = reindex.total || 0;
    var text = 'reindex ' + label;
    if (total > 0) {
      text += ' ' + current + '/' + total;
    }
    return text;
  }

  function formatSyncStatus(sync) {
    if (!sync) return '';
    // Suppress fully-idle state. Show "done" briefly so the user sees the
    // result, then hide on next loadStatus tick (the polling clears phase).
    if (!sync.running && !sync.phase) return '';
    var I18N = window.CHAT_I18N || {};
    if (sync.phase === 'scanning') return I18N.syncScanning || 'sync: scanning...';
    if (sync.phase === 'processing') {
      var current = sync.current || 0;
      var total = sync.total || 0;
      var text = 'sync ' + current + '/' + total;
      var fragments = [];
      if (sync.embedded) fragments.push(sync.embedded + ' emb');
      if (sync.summarized) fragments.push(sync.summarized + ' sum');
      if (sync.failed) fragments.push(sync.failed + ' err');
      if (fragments.length) text += ' (' + fragments.join(', ') + ')';
      return text;
    }
    if (sync.phase === 'done') {
      return sync.message ? ('sync: ' + sync.message) : (I18N.syncDone || 'sync: done');
    }
    if (sync.phase === 'done_with_errors') {
      return sync.message ? ('sync: ' + sync.message) : (I18N.syncDoneErrors || 'sync: done with errors');
    }
    if (sync.phase === 'error') {
      var tpl = I18N.syncError || 'sync error: {err}';
      return tpl.replace('{err}', sync.message || '?');
    }
    return '';
  }

  function loadStatus() {
    fetch('/assistant/status')
      .then(function (r) { return r.json(); })
        .then(function (data) {
          llmReady = data.llm_ready;
          var parts = [];
          var reindexLabel = formatReindexStatus(data.reindex);
          if (reindexLabel) {
            parts.push(reindexLabel);
          }
          // A sync that finished cleanly is shown by pollSyncStatus while it
          // is news; here it would sit in the status line for the rest of
          // the session ("sync: all entries processed"). Errors stay.
          var syncDone = data.sync && !data.sync.running && data.sync.phase === 'done';
          var syncLabel = syncDone ? '' : formatSyncStatus(data.sync);
          if (syncLabel) {
            parts.push(syncLabel);
          }
          if (data.llm_loading) {
            parts.push(formatLoadingStage(data.llm_loading_stage, data.llm_loading_progress));
          }
          if (data.total_entries > 0) {
            parts.push(data.embedded + '/' + data.total_entries + ' embedded');
          parts.push(data.summarized + '/' + data.total_entries + ' summarized');
          if (data.profile_version > 0) {
            parts.push('profile v' + data.profile_version);
          }
        }
        statusEl.textContent = parts.join(' · ');

        // Keep polling while model is loading
        if (data.llm_loading) {
          setTimeout(loadStatus, 1500);
        }
      })
      .catch(function () {});
  }

  function pollSyncStatus() {
    var interval = setInterval(function () {
      fetch('/assistant/status')
        .then(function (r) { return r.json(); })
        .then(function (data) {
          var parts = [];
          var syncLabel = formatSyncStatus(data.sync);
          if (syncLabel) parts.push(syncLabel);
          if (data.total_entries > 0) {
            parts.push(data.embedded + '/' + data.total_entries + ' embedded');
            parts.push(data.summarized + '/' + data.total_entries + ' summarized');
          }
          statusEl.textContent = parts.join(' · ');

          var sync = data.sync || {};
          if (!sync.running) {
            clearInterval(interval);
            // Surface failure details if any
            if (sync.phase === 'done_with_errors' && sync.errors && sync.errors.length) {
              var errLines = sync.errors.slice(0, 3).join('\n');
              console.warn('Sync errors:\n' + errLines);
            }
            // Refresh full status after a short pause so the "done" line
            // briefly stays visible.
            setTimeout(function () { loadStatus(); }, 4000);
          }
        })
        .catch(function () {
          var I18N = window.CHAT_I18N || {};
          clearInterval(interval);
          statusEl.textContent = I18N.syncFailed || 'Sync: request error';
        });
    }, 2000);
  }

  function pollStatus() {
    var interval = setInterval(function () {
      fetch('/assistant/status')
        .then(function (r) { return r.json(); })
        .then(function (data) {
          var parts = [];
          var reindexLabel = formatReindexStatus(data.reindex);
          if (reindexLabel) {
            parts.push(reindexLabel);
          }
          if (data.llm_loading) {
            parts.push('model loading...');
          }
          parts.push(data.embedded + '/' + data.total_entries + ' embedded');
          parts.push(data.summarized + '/' + data.total_entries + ' summarized');
          statusEl.textContent = parts.join(' · ');
          if (data.reindex && !data.reindex.running) {
            if (data.reindex.phase === 'done') {
              statusEl.textContent = 'Reindex complete';
              clearInterval(interval);
              setTimeout(function () { loadStatus(); }, 3000);
              return;
            }
            if (data.reindex.phase === 'error') {
              statusEl.textContent = 'Reindex error';
              clearInterval(interval);
              setTimeout(function () { loadStatus(); }, 3000);
              return;
            }
          }
        });
    }, 5000);
  }

  // Auto-resize textarea as user types
  function resizeInput() {
    inputEl.style.height = 'auto';
    inputEl.style.height = inputEl.scrollHeight + 'px';
  }
  inputEl.addEventListener('input', resizeInput);

  function sendMessage() {
    var text = inputEl.value.trim();
    if (!text || isStreaming) return;

    appendMessage('user', text);
    inputEl.value = '';
    try { localStorage.removeItem('assistant_draft'); } catch (e) {}
    inputEl.style.height = ''; // reset to CSS min-height
    inputEl.focus();

    streamResponse(text);
  }

  function initThinkingToggle() {
    if (!thinkingToggle) return;
    try {
      var stored = localStorage.getItem('assistant_thinking_enabled');
      if (stored !== null) {
        thinkingToggle.checked = stored === '1';
      }
      thinkingToggle.addEventListener('change', function () {
        localStorage.setItem('assistant_thinking_enabled', thinkingToggle.checked ? '1' : '0');
      });
    } catch (e) {
      // localStorage may be unavailable; ignore
    }
  }

  function scrollIfPinned() {
    if (pinnedToBottom) {
      messagesDiv.scrollTop = messagesDiv.scrollHeight;
    }
  }

  function appendMessage(role, content) {
    var avatars = window.CHAT_AVATARS || {};
    var row = document.createElement('div');
    row.className = 'chat-row chat-row-' + role;

    var bubble = document.createElement('div');
    bubble.className = 'chat-bubble chat-bubble-' + role;
    bubble.textContent = content;

    // User avatar is still an <img> (their profile photo). The AI avatar
    // is a themable <div> driven by --avatar-bg / --avatar-color in CSS
    // — see .chat-avatar-bot in chat.css. This matches the server-rendered
    // history above and lets Customization restyle it live.
    var avatar;
    if (role === 'user') {
      avatar = document.createElement('img');
      avatar.className = 'chat-avatar';
      avatar.alt = 'You';
      avatar.src = avatars.user || '/static/images/usernophoto.png';
    } else {
      avatar = document.createElement('div');
      avatar.className = 'chat-avatar chat-avatar-bot';
      avatar.setAttribute('role', 'img');
      avatar.setAttribute('aria-label', 'AI');
    }

    if (role === 'assistant') {
      row.appendChild(avatar);
      row.appendChild(bubble);
    } else {
      row.appendChild(bubble);
      row.appendChild(avatar);
    }

    messagesDiv.appendChild(row);
    messagesDiv.scrollTop = messagesDiv.scrollHeight;
    pinnedToBottom = true;
    return bubble;
  }

  /**
   * Collapse runs of 2+ blank lines into a single blank line and trim edges.
   */
  function collapseBlankLines(text) {
    if (!text) return '';
    var lines = text.replace(/\r\n?/g, '\n').split('\n');
    var output = [];
    var lastBlank = false;

    for (var i = 0; i < lines.length; i++) {
      var line = lines[i].replace(/[ \t]+$/g, '');
      if (!line.trim()) {
        if (lastBlank) continue;
        lastBlank = true;
        output.push('');
        continue;
      }
      lastBlank = false;
      output.push(line);
    }

    while (output.length && output[0] === '') output.shift();
    while (output.length && output[output.length - 1] === '') output.pop();
    return output.join('\n');
  }

  /**
   * Convert raw text with <think>...</think> to HTML with collapsible details.
   */
  function renderThinkBlocks(text) {
    // The titles are translated; the page passed them and they were never read.
    var I18N_THINK = window.CHAT_I18N || {};
    var result = '';
    var normalized = text || '';
    if (normalized.indexOf('<think>') === -1 && normalized.indexOf('</think>') !== -1) {
      normalized = '<think>' + normalized;
    }
    var remaining = normalized;
    var thinkIndex = 0;

    while (true) {
      var openIdx = remaining.indexOf('<think>');
      if (openIdx === -1) break;

      // Text before <think>
      result += renderMarkdown(remaining.substring(0, openIdx));

      var afterOpen = remaining.substring(openIdx + 7);
      var closeIdx = afterOpen.indexOf('</think>');

      if (closeIdx !== -1) {
        // Complete think block
        var thinkContent = collapseBlankLines(afterOpen.substring(0, closeIdx));
        result += '<details class="think-block" data-think-index="' + thinkIndex + '"><summary>' + escapeHtml(I18N_THINK.thoughtProcess || 'thought process') + '</summary><div class="think-content">' +
          renderMarkdown(thinkContent) + '</div></details>';
        remaining = afterOpen.substring(closeIdx + 8);
        thinkIndex += 1;
      } else {
        // Unclosed think block (still streaming) — hide content for now
        var thinkContent = collapseBlankLines(afterOpen);
        result += '<details class="think-block think-streaming" data-think-index="' + thinkIndex + '"><summary>' + escapeHtml(I18N_THINK.thinking || 'thinking...') + '</summary><div class="think-content">' +
          renderMarkdown(thinkContent) + '</div></details>';
        remaining = '';
        thinkIndex += 1;
      }
    }

    result += renderMarkdown(remaining);
    return result;
  }

  function warmupModel() {
    fetch('/assistant/warmup', { method: 'POST' })
      .catch(function () {});
  }

  function renderMarkdown(text) {
    initMarkdown();
    if (markdownLib) {
      return markdownLib.parse(text || '');
    }
    return formatInlineMarkdown(escapeHtml(text || ''));
  }

  function formatInlineMarkdown(text) {
    // Minimal fallback if marked is not available
    var formatted = text.replace(/\*\*([\s\S]+?)\*\*/g, '<strong>$1</strong>');
    formatted = formatted.replace(/__([\s\S]+?)__/g, '<strong>$1</strong>');
    formatted = formatted.replace(/`([^`]+)`/g, '<code>$1</code>');
    return formatted;
  }

  var markdownLib = null;
  var markdownReady = false;

  function initMarkdown() {
    if (markdownReady) return;
    markdownReady = true;
    if (!window.marked || typeof window.marked.parse !== 'function') {
      return;
    }

    markdownLib = window.marked;
    var renderer = new markdownLib.Renderer();

    // marked 13+ hands a renderer one TOKEN object, not the old positional
    // (href, title, text). The bundled library is v17, and these overrides
    // were still written for the old form: a link in a reply came out as
    // "undefined", raw HTML as "[object Object]". Both forms are read here,
    // so the file keeps working whichever marked build sits beside it.
    function inlineText(self, token) {
      if (self && self.parser && token.tokens) {
        return self.parser.parseInline(token.tokens);
      }
      return escapeHtml(token.text || '');
    }

    renderer.html = function (html) {
      var raw = (html && typeof html === 'object') ? (html.raw || html.text || '') : html;
      return escapeHtml(raw || '');
    };

    renderer.link = function (href, title, text) {
      if (href && typeof href === 'object') {
        var token = href;
        href = token.href;
        title = token.title;
        text = inlineText(this, token);
      }
      var safeHref = sanitizeUrl(href);
      if (!safeHref) {
        return text || '';
      }
      var titleAttr = title ? ' title="' + escapeHtml(title) + '"' : '';
      return '<a href="' + escapeHtml(safeHref) + '"' + titleAttr + ' rel="noopener noreferrer" target="_blank">' + (text || '') + '</a>';
    };

    renderer.image = function (href, title, text) {
      if (href && typeof href === 'object') {
        var token = href;
        href = token.href;
        title = token.title;
        text = token.text;
      }
      var safeHref = sanitizeUrl(href);
      if (!safeHref) {
        return escapeHtml(text || '');
      }
      var titleAttr = title ? ' title="' + escapeHtml(title) + '"' : '';
      var altText = escapeHtml(text || '');
      return '<img src="' + escapeHtml(safeHref) + '" alt="' + altText + '"' + titleAttr + '>';
    };

    markdownLib.setOptions({
      gfm: true,
      breaks: true,
      renderer: renderer
    });
  }

  function sanitizeUrl(href) {
    if (!href) return '';
    var value = ('' + href).trim();
    if (!value) return '';
    var lower = value.toLowerCase();
    if (lower.startsWith('javascript:') || lower.startsWith('data:') || lower.startsWith('vbscript:')) {
      return '';
    }
    if (lower.startsWith('http://') || lower.startsWith('https://') || lower.startsWith('mailto:') || lower.startsWith('tel:')) {
      return value;
    }
    if (value.startsWith('/') || value.startsWith('#') || value.startsWith('./') || value.startsWith('../')) {
      return value;
    }
    return '';
  }

  function getThinkState(container) {
    var state = thinkOpenState.get(container);
    if (!state) {
      state = {};
      thinkOpenState.set(container, state);
    }
    return state;
  }

  function applyThinkOpenStates(container) {
    if (!container) return;
    var state = getThinkState(container);
    var blocks = container.querySelectorAll('details.think-block');
    for (var i = 0; i < blocks.length; i++) {
      var index = blocks[i].getAttribute('data-think-index');
      if (index !== null && Object.prototype.hasOwnProperty.call(state, index)) {
        blocks[i].open = state[index];
      }
    }
  }

  function renderAssistantMessage(container, text) {
    container.innerHTML = renderThinkBlocks(text);
    applyThinkOpenStates(container);
    if (container && container.dataset && container.dataset.continuation === '1') {
      var indicator = document.createElement('div');
      indicator.className = 'chat-continue-indicator';
      indicator.textContent = (window.CHAT_I18N && window.CHAT_I18N.continuation) || 'response continuation...';
      container.appendChild(indicator);
    }
  }

  function escapeHtml(text) {
    var div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
  }

  function streamResponse(userMessage) {
    isStreaming = true;
    sendBtn.disabled = true;
    sendBtn.textContent = '...';

    var assistantDiv = appendMessage('assistant', '');
    var fullText = '';
    var loadingHintInterval = null;
    var dotCount = 0;
    // Once the reply has ended or failed, nothing may repaint the bubble
    // with "preparing…": a status poll still in flight when the error
    // arrived used to land afterwards and replace the error with a hint
    // that then stayed there for good.
    var finished = false;
    var errorShown = false;

    // Always show a waiting indicator until the first token arrives
    function showWaitingHint(text) {
      if (!fullText && !finished && !errorShown) {
        assistantDiv.innerHTML = '<span class="chat-waiting-hint">' + text + '</span>';
        scrollIfPinned();
      }
    }

    var I18N = window.CHAT_I18N || {};
    if (!llmReady) {
      showWaitingHint(I18N.loadingModelWait || 'Loading model, please wait...');
      loadingHintInterval = setInterval(function () {
        fetch('/assistant/status')
          .then(function (r) { return r.json(); })
          .then(function (data) {
            if (fullText) return;
            if (data.llm_loading) {
              showWaitingHint(formatLoadingStage(data.llm_loading_stage, data.llm_loading_progress));
            } else {
              showWaitingHint(I18N.preparing || 'Preparing response...');
            }
          }).catch(function () {});
      }, 1500);
    } else {
      // Model is ready but context assembly + first token still takes time
      var genBase = I18N.generating || 'Generating response';
      showWaitingHint(genBase + '...');
      loadingHintInterval = setInterval(function () {
        if (fullText) return;
        dotCount = (dotCount + 1) % 4;
        var dots = '.'.repeat(dotCount || 1);
        showWaitingHint(genBase + dots);
      }, 600);
    }

    fetch('/assistant/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        message: userMessage,
        enable_thinking: thinkingToggle ? !!thinkingToggle.checked : false
      })
    })
      .then(function (response) {
        var reader = response.body.getReader();
        var decoder = new TextDecoder();
        var buffer = '';

        function read() {
          return reader.read().then(function (result) {
            if (result.done) {
              finish();
              return;
            }

            buffer += decoder.decode(result.value, { stream: true });

            var lines = buffer.split('\n');
            buffer = lines.pop();

            for (var i = 0; i < lines.length; i++) {
              var line = lines[i].trim();
              if (!line.startsWith('data: ')) continue;
              var payload = line.substring(6);

              if (payload === '[DONE]') {
                finish();
                return;
              }

              try {
                var data = JSON.parse(payload);
                if (data.context) {
                  updateContextBar(data.context.pct);
                }
                // Tool routing — server may emit multiple `tool` events
                // (1-3 per turn) before the main reply starts streaming.
                // Each one tells us what data the AI is fetching; we
                // accumulate them so the user sees the full sequence.
                if (data.tool && !fullText) {
                  if (!window.__toolHints) window.__toolHints = [];
                  var I18N2 = window.CHAT_I18N || {};
                  var about = I18N2.about || 'about';
                  var forP = I18N2.forPeriod || 'for';
                  var hint = I18N2.diaryData || 'diary data';
                  if ((data.tool === 'person_history' || data.tool === 'person_deep') &&
                      data.args && data.args.name) {
                    hint = about + ' ' + data.args.name;
                  } else if (data.tool === 'entries_query' && data.args) {
                    var q = data.args;
                    if (q.person) hint = about + ' ' + q.person;
                    else if (q.word) hint = '«' + String(q.word).split('|')[0] + '»';
                    if (q.start) {
                      var e0 = q.end || q.start;
                      hint = (q.person || q.word ? hint + ', ' : '') + forP + ' ' +
                        (e0 === q.start ? q.start : q.start + '…' + e0);
                    }
                  } else if (data.tool === 'what_changed' && data.args && data.args.period_b) {
                    hint = (I18N2.periodCompare || 'period comparison') + ' ' +
                      String(data.args.period_a).replace('..', '…') + ' / ' +
                      String(data.args.period_b).replace('..', '…');
                  } else if (data.tool === 'person_history' && data.args && data.args.name) {
                    hint = about + ' ' + data.args.name;
                  } else if (data.tool === 'period_entries' && data.args && data.args.start) {
                    // An exact range from the scenario router: a week, a season.
                    var s0 = data.args.start, s1 = data.args.end || s0;
                    hint = forP + ' ' + (s1 === s0 ? s0 : s0 + '…' + s1);
                  } else if (data.tool === 'period_entries' && data.args) {
                    var y = data.args.year;
                    var m = data.args.month;
                    hint = m
                      ? forP + ' ' + y + '-' + (m < 10 ? '0' + m : m)
                      : forP + ' ' + y;
                  } else if (data.tool === 'search_topic' && data.args && data.args.query) {
                    hint = '«' + data.args.query + '»';
                  } else if (data.tool === 'mood_trend' && data.args) {
                    var d = data.args.window_days || 30;
                    hint = (I18N2.moodTrend || 'mood trend for') + ' ' + d + ' d.';
                  } else if (data.tool === 'compare_periods' && data.args) {
                    hint = (I18N2.periodCompare || 'period comparison') + ' ' +
                      String(data.args.period_a).replace('..', '…') + ' / ' +
                      String(data.args.period_b).replace('..', '…');
                  }
                  window.__toolHints.push(hint);
                  var fetchTpl = I18N2.fetchingData || 'Fetching data: {what}';
                  showWaitingHint(fetchTpl.replace('{what}', window.__toolHints.join(', ')) + '...');
                }
                if (data.tool_done && !fullText) {
                  window.__toolHints = [];
                  var I18N3 = window.CHAT_I18N || {};
                  showWaitingHint(I18N3.thinkingResponse || 'Thinking about a response...');
                }
                if (data.token) {
                  if (!fullText && loadingHintInterval) {
                    clearInterval(loadingHintInterval);
                    loadingHintInterval = null;
                    llmReady = true;
                  }
                  fullText += data.token;
                  // Render with think block handling
                  renderAssistantMessage(assistantDiv, fullText);
                  scrollIfPinned();
                }
                if (data.event === 'continuation') {
                  assistantDiv.dataset.continuation = '1';
                  renderAssistantMessage(assistantDiv, fullText);
                  scrollIfPinned();
                }
                if (data.error) {
                  errorShown = true;
                  assistantDiv.textContent = data.error;
                  assistantDiv.classList.add('chat-bubble-error');
                }
              } catch (e) {
                // ignore parse errors
              }
            }

            return read();
          });
        }

        return read();
      })
      .catch(function (err) {
        if (!fullText) {
          errorShown = true;
          assistantDiv.textContent = (window.CHAT_I18N && window.CHAT_I18N.connectionError) || 'Connection error. Check whether the model is loaded.';
          assistantDiv.classList.add('chat-bubble-error');
        }
        finish();
      });

    function finish() {
      if (loadingHintInterval) {
        clearInterval(loadingHintInterval);
        loadingHintInterval = null;
      }
      finished = true;
      isStreaming = false;
      sendBtn.disabled = false;
      sendBtn.textContent = (window.CHAT_I18N && window.CHAT_I18N.send) || 'Send';
      // A failed reply says nothing about the model being loaded.
      if (!errorShown) llmReady = true;
      // Final render to ensure closed think blocks — unless the bubble is
      // showing an error, which the re-render would wipe.
      if (fullText && !errorShown) {
        if (assistantDiv.dataset) {
          delete assistantDiv.dataset.continuation;
        }
        renderAssistantMessage(assistantDiv, fullText);
      }
    }
  }
})();
