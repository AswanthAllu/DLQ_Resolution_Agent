// IBM MQ DLQ Resolution Agent - Streamlined Frontend Logic

let currentMessages = [];
let pollTimer = null;
let isFetching = false;
const analysisCache = new Map();
const chatSessions = new Map();
const expandedAnalysisRows = new Set();

// DOM Elements
const qmgrInput = document.getElementById('qmgr');
const hostInput = document.getElementById('host');
const portInput = document.getElementById('port');
const channelInput = document.getElementById('channel');
const dlqInput = document.getElementById('dlq');
const userIdInput = document.getElementById('userId');
const passwordInput = document.getElementById('password');

const connStatusBadge = document.getElementById('connStatusBadge');
const connStatusText = document.getElementById('connStatusText');
const btnToggleConnPanel = document.getElementById('btnToggleConnPanel');
const connPanel = document.getElementById('connPanel');
const btnTestConn = document.getElementById('btnTestConn');
const btnSaveConfig = document.getElementById('btnSaveConfig');
const testConnAlert = document.getElementById('testConnAlert');

const metricCurDepth = document.getElementById('metricCurDepth');
const tableFilter = document.getElementById('tableFilter');
const messagesTable = document.getElementById('messagesTable');
const messagesTableBody = document.getElementById('messagesTableBody');
const emptyState = document.getElementById('emptyState');
const loadingIndicator = document.getElementById('loadingIndicator');
const btnTogglePassword = document.getElementById('btnTogglePassword');
const caseList = document.getElementById('caseList');
const btnRefreshCases = document.getElementById('btnRefreshCases');

// Toast helper
function showToast(message, type = 'info') {
  const container = document.getElementById('toastContainer');
  if (!container) return;
  const toast = document.createElement('div');
  toast.className = `toast toast-${type}`;
  toast.textContent = message;
  container.appendChild(toast);
  setTimeout(() => {
    toast.style.opacity = '0';
    setTimeout(() => toast.remove(), 200);
  }, 3500);
}

// Toggle password visibility
if (btnTogglePassword && passwordInput) {
  btnTogglePassword.addEventListener('click', () => {
    const isPass = passwordInput.getAttribute('type') === 'password';
    passwordInput.setAttribute('type', isPass ? 'text' : 'password');
    btnTogglePassword.textContent = isPass ? '🔒' : '👁️';
  });
}

// Toggle Configuration Settings Panel
if (btnToggleConnPanel && connPanel) {
  btnToggleConnPanel.addEventListener('click', () => {
    connPanel.classList.toggle('hidden');
  });
}

// Gather config object from form inputs
function getConnectionConfig() {
  return {
    qmgr: (qmgrInput.value || '').trim(),
    host: (hostInput.value || '').trim() || 'localhost',
    port: parseInt((portInput.value || '1415').trim(), 10) || 1415,
    channel: (channelInput.value || '').trim() || 'SYSTEM.ADMIN.SVRCONN',
    dlq: (dlqInput.value || '').trim() || 'SYSTEM.DEAD.LETTER.QUEUE',
    userId: (userIdInput.value || '').trim(),
    password: passwordInput.value || ''
  };
}

function setConnStatus(connected, qmgr = '') {
  if (connected) {
    connStatusBadge.className = 'status-pill status-connected';
    connStatusText.textContent = `Connected: ${qmgr || 'MQ'}`;
  } else {
    connStatusBadge.className = 'status-pill status-disconnected';
    connStatusText.textContent = 'Disconnected';
  }
}

// 1. Load initial config from server (reads config.json first, then .env)
async function loadInitialConfig() {
  try {
    const res = await fetch('/api/config');
    const data = await res.json();
    if (data.qmgr) qmgrInput.value = data.qmgr;
    if (data.host) hostInput.value = data.host;
    if (data.port) portInput.value = data.port;
    if (data.channel) channelInput.value = data.channel;
    if (data.dlq) dlqInput.value = data.dlq;
    if (data.userId) userIdInput.value = data.userId;
    if (data.password) passwordInput.value = data.password;
  } catch (err) {
    console.warn('Could not load initial config:', err);
  }
}

// 2. Save settings button (persists to config.json; takes precedence over .env)
if (btnSaveConfig) {
  btnSaveConfig.addEventListener('click', async () => {
    const cfg = getConnectionConfig();
    btnSaveConfig.disabled = true;
    btnSaveConfig.textContent = 'Saving...';
    try {
      const res = await fetch('/api/config/save', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(cfg)
      });
      const data = await res.json();
      if (data.success) {
        showToast('Settings saved successfully! Active config updated.', 'success');
        // Immediately fetch messages with newly saved connection settings
        fetchDlqMessagesDirect(true);
      } else {
        showToast(`Save failed: ${data.error}`, 'error');
      }
    } catch (err) {
      showToast(`Network error saving settings: ${err.message}`, 'error');
    } finally {
      btnSaveConfig.disabled = false;
      btnSaveConfig.textContent = 'Save Settings';
    }
  });
}

// 3. Test connection button
if (btnTestConn) {
  btnTestConn.addEventListener('click', async () => {
    const cfg = getConnectionConfig();
    btnTestConn.disabled = true;
    btnTestConn.textContent = 'Testing...';
    testConnAlert.className = 'alert-box hidden';
    testConnAlert.innerHTML = '';

    try {
      const res = await fetch('/api/test-connection', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(cfg)
      });
      const result = await res.json();
      if (result.success) {
        testConnAlert.className = 'alert-box alert-success';
        testConnAlert.innerHTML = `<strong>Connected!</strong> Queue Manager <strong>${cfg.qmgr}</strong> on ${cfg.host}:${cfg.port}. Current DLQ Depth: <strong>${result.curDepth}</strong>.`;
        setConnStatus(true, cfg.qmgr);
        showToast(`Connected to ${cfg.qmgr}!`, 'success');
        metricCurDepth.textContent = result.curDepth;
      } else {
        testConnAlert.className = 'alert-box alert-error';
        testConnAlert.textContent = `Connection failed: ${result.error || 'Unknown error'}`;
        setConnStatus(false);
        showToast('Connection failed', 'error');
      }
    } catch (err) {
      testConnAlert.className = 'alert-box alert-error';
      testConnAlert.textContent = `Network error: ${err.message}`;
      setConnStatus(false);
    } finally {
      btnTestConn.disabled = false;
      btnTestConn.textContent = 'Test Connection';
    }
  });
}

// 4. Fetch messages directly from connected IBM MQ DLQ (NOT from sqlite database)
async function fetchDlqMessagesDirect(showSpinner = false) {
  if (isFetching) return { success: false, error: 'DLQ refresh already in progress.' };
  isFetching = true;
  const cfg = getConnectionConfig();
  let fetchOutcome = { success: false, messages: [] };

  if (showSpinner && currentMessages.length === 0) {
    loadingIndicator.classList.remove('hidden');
    emptyState.classList.add('hidden');
    messagesTable.classList.add('hidden');
  }

  try {
    const res = await fetch('/api/triage', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg)
    });
    const result = await res.json();

    if (result.success) {
      setConnStatus(true, result.qmgr || cfg.qmgr);
      metricCurDepth.textContent = result.curDepth != null ? result.curDepth : (result.messages || []).length;
      const nextMessages = result.messages || [];
      const previousIds = currentMessages.map(item => item.msgId || item.index).join('|');
      const nextIds = nextMessages.map(item => item.msgId || item.index).join('|');
      currentMessages = nextMessages;
      if (previousIds !== nextIds) renderTable();
      fetchOutcome = { success: true, messages: nextMessages };
    } else {
      setConnStatus(false);
      // If error occurs, keep last depth or show disconnected
      console.warn('Direct DLQ fetch reported error:', result.error);
    }
  } catch (err) {
    setConnStatus(false);
    console.warn('Network error fetching from DLQ:', err);
  } finally {
    isFetching = false;
    loadingIndicator.classList.add('hidden');
  }
  return fetchOutcome;
}

// Lightweight Markdown Renderer with Copyable Code Blocks
function renderMarkdown(md) {
  if (!md) return '<p class="text-muted italic">No content generated.</p>';

  let html = md
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');

  // Code blocks: ```lang ... ```
  html = html.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (match, lang, code) => {
    return `<pre><code class="language-${lang}">${code.trim()}</code></pre>`;
  });

  // Headers
  html = html.replace(/^#### (.*$)/gim, '<h4>$1</h4>');
  html = html.replace(/^### (.*$)/gim, '<h3>$1</h3>');
  html = html.replace(/^## (.*$)/gim, '<h2>$1</h2>');
  html = html.replace(/^# (.*$)/gim, '<h1>$1</h1>');

  // Inline formatting
  html = html.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
  html = html.replace(/\*(.*?)\*/g, '<em>$1</em>');
  html = html.replace(/`([^`]+)`/g, '<code>$1</code>');

  // Unordered list items
  html = html.replace(/^\s*[-*]\s+(.*$)/gim, '<li>$1</li>');
  html = html.replace(/(<li>[\s\S]*?<\/li>)/g, '<ul>$1</ul>');
  html = html.replace(/<\/ul>\s*<ul>/g, ''); // merge adjacent lists

  // Line breaks & paragraphs
  html = html.replace(/\n\n+/g, '</p><p>');
  html = `<p>${html}</p>`;
  html = html.replace(/<p>\s*<\/p>/g, '');
  html = html.replace(/<p>\s*(<h[1-4]>)/g, '$1');
  html = html.replace(/(<\/h[1-4]>)\s*<\/p>/g, '$1');
  html = html.replace(/<p>\s*(<pre>[\s\S]*?<\/pre>)\s*<\/p>/g, '$1');
  html = html.replace(/<p>\s*(<ul>[\s\S]*?<\/ul>)\s*<\/p>/g, '$1');

  return html;
}

function chatBubble(role, text, tone = '') {
  const bubble = document.createElement('div');
  bubble.className = `dlq-chat-bubble ${role === 'operator' ? 'operator' : 'agent'} ${tone}`;
  const label = document.createElement('strong');
  label.textContent = role === 'operator' ? 'OPERATOR' : 'AGENT';
  const content = document.createElement('div');
  content.className = 'dlq-chat-text';
  content.innerHTML = renderMarkdown(text);
  bubble.append(label, content);
  return bubble;
}

function renderCaseChat(session, panel, message, busy = false) {
  panel.replaceChildren();
  panel.classList.add('dlq-chat-panel');
  const transcript = document.createElement('div');
  transcript.className = 'dlq-chat-transcript';
  transcript.appendChild(chatBubble('agent', session.analysis));
  const plan = session.plan || {};
  const summary = [
    `Recommendation: ${plan.action || 'HOLD'}`,
    `Root cause: ${plan.rootCause || message.reasonName || `MQ reason ${message.reasonCode || 'unknown'}`}`,
    `Remediation: ${plan.remediation || 'Keep the message on the DLQ and investigate.'}`,
    `Destination check: ${(plan.destinationProbe || {}).status || 'NOT_CHECKED'}`,
    ...(plan.blockers || []).map(item => `Safety check: ${item}`),
  ].join('\n\n');
  transcript.appendChild(chatBubble('agent', summary));
  session.turns.forEach(turn => transcript.appendChild(chatBubble(turn.role, turn.text, turn.tone || '')));
  if (busy) {
    transcript.appendChild(chatBubble('agent', 'Working through the approved action and checking the MQ outcome…', 'working'));
  }
  panel.appendChild(transcript);

  if (session.state === 'awaiting_decision') {
    const prompt = document.createElement('p');
    prompt.className = 'dlq-chat-prompt';
    const isHold = plan.action === 'HOLD';
    prompt.textContent = isHold
      ? 'Acknowledge HOLD to record that you are keeping this message on the DLQ. This does not resolve the message or perform an MQ action.'
      : 'Review this proposed replay. Approval records the operator decision; a resolution is shown only after the MQ outcome is verified.';
    const actions = document.createElement('div');
    actions.className = 'dlq-chat-actions';
    const approve = document.createElement('button');
    approve.className = 'btn btn-primary';
    approve.type = 'button';
    approve.textContent = isHold ? 'Acknowledge HOLD' : 'Approve replay proposal';
    approve.addEventListener('click', () => approveCaseResolution(session, panel, message));
    const reject = document.createElement('button');
    reject.className = 'btn btn-outline';
    reject.type = 'button';
    reject.textContent = 'Reject / keep on DLQ';
    reject.addEventListener('click', () => rejectCaseResolution(session, panel, message));
    actions.append(approve, reject);
    panel.append(prompt, actions);
  } else if (session.state === 'blocked') {
    const note = document.createElement('p');
    note.className = 'dlq-chat-prompt';
    note.textContent = 'The case is not resolved. Re-analyze after an administrator addresses the blocker. The agent will not retry a write automatically.';
    panel.appendChild(note);
    const retry = document.createElement('button');
    retry.className = 'btn btn-outline';
    retry.type = 'button';
    retry.textContent = 'Re-check MQ and re-analyze';
    retry.addEventListener('click', () => reanalyzeCase(session, panel, message));
    panel.appendChild(retry);
  } else if (session.state === 'held') {
    const note = document.createElement('p');
    note.className = 'dlq-chat-prompt';
    note.textContent = `HELD — NOT RESOLVED. No MQ action was performed; the message remains on the DLQ. ${plan.remediation || 'Address the reported blocker, then refresh MQ evidence and re-analyze before considering replay.'} Re-check MQ and re-analyze before considering replay.`;
    panel.appendChild(note);
    const retry = document.createElement('button');
    retry.className = 'btn btn-outline';
    retry.type = 'button';
    retry.textContent = 'Re-check MQ and re-analyze';
    retry.addEventListener('click', () => reanalyzeCase(session, panel, message));
    panel.appendChild(retry);
  } else if (session.state === 'resolved') {
    const note = document.createElement('p');
    note.className = 'dlq-chat-prompt resolved';
    note.textContent = 'Resolution verified: the action completed and the message is no longer present on the DLQ.';
    panel.appendChild(note);
  }

  if (session.state !== 'working' && session.state !== 'resolved') {
    const form = document.createElement('form');
    form.className = 'dlq-chat-input-row';
    const input = document.createElement('input');
    input.type = 'text';
    input.placeholder = 'Ask the agent about this failure…';
    input.setAttribute('aria-label', 'Ask the agent a follow-up question');
    const send = document.createElement('button');
    send.className = 'btn btn-secondary';
    send.type = 'submit';
    send.textContent = 'Send';
    form.append(input, send);
    form.addEventListener('submit', event => {
      event.preventDefault();
      const question = input.value.trim();
      if (question) askAgentFollowup(session, panel, message, question);
    });
    panel.appendChild(form);
  }
}

async function reanalyzeCase(session, panel, message) {
  session.state = 'working';
  renderCaseChat(session, panel, message, true);
  try {
    const response = await fetch('/api/pipeline/run', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        config: getConnectionConfig(), targetMsgId: message.msgId || '',
        triggerType: 'manual_triage', operatorId: 'console-reviewer',
        customQuery: 'Re-check the current MQ evidence after operator remediation. Report only actions that were verified.'
      })
    });
    const result = await response.json();
    if (!response.ok || !result.success) throw new Error(result.error || 'Re-analysis failed.');
    const previousPlan = session.plan || {};
    session.caseId = result.caseId;
    session.analysis = result.analysis || 'I refreshed the available evidence.';
    session.plan = result.recoveryPlan || {};
    session.state = ['HOLD', 'REPLAY_CANDIDATE'].includes(session.plan.action) || result.status === 'PAUSED_FOR_APPROVAL'
      ? 'awaiting_decision' : 'blocked';
    const recommendationChanged = previousPlan.action !== session.plan.action;
    const destinationChanged = previousPlan.destinationProbe?.status !== session.plan.destinationProbe?.status;
    const changeText = recommendationChanged || destinationChanged
      ? `The new analysis reports ${recommendationChanged ? `a recommendation change from ${previousPlan.action || 'unknown'} to ${session.plan.action || 'unknown'}` : 'a destination-check status change'}${destinationChanged ? ` (destination check: ${previousPlan.destinationProbe?.status || 'unknown'} → ${session.plan.destinationProbe?.status || 'unknown'})` : ''}.`
      : `The recommendation remains ${session.plan.action || 'unknown'}; no change in recommendation or destination-check status was detected.`;
    const rootCause = String(session.plan.rootCause || 'the reported blocker is still unresolved').replace(/[.\s]+$/, '');
    const destinationStatus = session.plan.destinationProbe?.status || 'NOT_CHECKED';
    const holdReason = session.plan.action === 'HOLD'
      ? ` The message remains on HOLD because ${rootCause}. Destination check: ${destinationStatus}.`
      : '';
    session.turns.push({ role: 'agent', text: `MQ evidence was re-checked. ${changeText}${holdReason}` });
    await refreshCases();
  } catch (error) {
    session.state = 'blocked';
    session.turns.push({ role: 'agent', text: `I could not verify a resolution: ${error.message}`, tone: 'error' });
  }
  renderCaseChat(session, panel, message);
}

async function askAgentFollowup(session, panel, message, question) {
  const priorState = session.state;
  session.turns.push({ role: 'operator', text: question });
  session.state = 'working';
  renderCaseChat(session, panel, message, true);
  try {
    const history = session.turns.map(turn => `${turn.role.toUpperCase()}: ${turn.text}`).join('\n');
    const response = await fetch('/api/agent/analyze', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        config: getConnectionConfig(), messages: [message], stream: false,
        customQuery: `Case ${session.caseId || ''}. Conversation so far:\n${history}\n\nAnswer the latest operator question using available evidence. Do not say the message is resolved unless the MQ outcome was verified. Latest question: ${question}`
      })
    });
    const result = await response.json();
    if (!response.ok || !result.success) throw new Error(result.error || 'Agent response failed.');
    session.turns.push({ role: 'agent', text: result.analysis || 'I have no additional verified findings.' });
  } catch (error) {
    session.turns.push({ role: 'agent', text: `I could not answer from current evidence: ${error.message}`, tone: 'error' });
  }
  session.state = session.plan?.action === 'HOLD' && priorState === 'held' ? 'held' : 'awaiting_decision';
  renderCaseChat(session, panel, message);
}

async function analyzeDlqMessage(message, panel, btn) {
  const cacheKey = message.msgId || String(message.index);
  const existing = chatSessions.get(cacheKey);
  if (existing) {
    renderCaseChat(existing, panel, message);
    return;
  }

  btn.disabled = true;
  btn.textContent = 'Analyzing…';
  panel.classList.add('dlq-chat-panel');
  panel.innerHTML = '<div class="dlq-chat-loading"><div class="spinner"></div><span>Agent is checking MQ evidence and preparing a recommendation…</span></div>';
  try {
    const response = await fetch('/api/pipeline/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        config: getConnectionConfig(),
        targetMsgId: message.msgId || '',
        triggerType: 'manual_triage',
        operatorId: 'console-reviewer',
        customQuery: 'Give the operator the root cause, evidence, remediation and recommendation. Do not claim a change or replay has happened.'
      })
    });
    const result = await response.json();
    if (!response.ok || !result.success) throw new Error(result.error || `Agent returned HTTP ${response.status}`);

    const plan = result.recoveryPlan || {};
    const session = {
      caseId: result.caseId,
      analysis: result.analysis || 'I inspected the available MQ evidence.',
      plan,
      state: result.status === 'PAUSED_FOR_APPROVAL' || plan.action === 'HOLD' || plan.action === 'REPLAY_CANDIDATE' ? 'awaiting_decision' : 'blocked',
      turns: [],
    };
    chatSessions.set(cacheKey, session);
    analysisCache.set(cacheKey, session.analysis);
    renderCaseChat(session, panel, message);
    await refreshCases();
  } catch (err) {
    panel.textContent = `Analysis failed: ${err.message}`;
    showToast(`Analysis failed: ${err.message}`, 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Hide Analysis';
  }
}

async function approveCaseResolution(session, panel, message) {
  const isHold = session.plan?.action === 'HOLD';
  const operatorId = window.prompt('Enter your operator name for the audit record (this name is recorded but is not authenticated):');
  if (!operatorId?.trim()) return;
  session.turns.push({ role: 'operator', text: isHold ? 'Acknowledge HOLD; keep the message on the DLQ.' : 'Approve replay proposal', tone: '' });
  session.state = 'working';
  renderCaseChat(session, panel, message, true);
  try {
    const response = await fetch('/api/guardrails/decide', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        caseId: session.caseId,
        decision: 'APPROVED',
        operatorId: operatorId.trim(),
        reason: isHold ? 'Operator acknowledged HOLD; keep message on DLQ.' : 'Operator approved the proposed replay.',
        config: getConnectionConfig(),
      })
    });
    const result = await response.json();
    if (isHold && response.ok && result.success && result.status === 'HELD') {
      session.state = 'held';
      session.turns.push({ role: 'agent', text: `HELD — NOT RESOLVED. HOLD acknowledgement recorded for audit; the operator name is not authenticated. No MQ action was performed and the message remains on the DLQ. Remediation: ${session.plan?.remediation || 'Address the reported blocker, then refresh MQ evidence and re-analyze before considering replay.'}`, tone: 'error' });
      renderCaseChat(session, panel, message);
      await refreshCases();
      return;
    }
    const execution = result.execution || {};
    const actionVerified = response.ok && result.success && execution.success &&
      execution.outcomeVerified === true && execution.messageRemovedFromDlq === true &&
      execution.destinationConfirmed === true;
    if (actionVerified) {
      const dlqCheck = await fetchDlqMessagesDirect(false);
      const stillPresent = !dlqCheck.success || dlqCheck.messages.some(item => item.msgId === message.msgId);
      if (!stillPresent) {
        session.state = 'resolved';
        session.turns.push({ role: 'agent', text: 'The approved replay completed. MQ verified the destination outcome, and a fresh DLQ browse confirms this message is no longer present.', tone: 'success' });
      } else {
        session.state = 'blocked';
        session.turns.push({ role: 'agent', text: 'NOT RESOLVED. The message is still present on the DLQ or the verification browse failed. It remains visible for review.', tone: 'error' });
      }
      const archive = document.getElementById('resolutionChatArchive');
      const archiveBody = document.getElementById('resolutionChatBody');
      if (session.state === 'resolved' && archive && archiveBody) {
        archive.classList.remove('hidden');
        renderCaseChat(session, archiveBody, message);
        chatSessions.delete(message.msgId || String(message.index));
        analysisCache.delete(message.msgId || String(message.index));
        expandedAnalysisRows.delete(message.msgId || String(message.index));
      }
    } else {
      session.state = 'blocked';
      const error = execution.error || result.error || result.message || 'The action did not return verified replay and DLQ removal evidence.';
      session.turns.push({ role: 'agent', text: `NOT RESOLVED. ${error}\n\nNo successful resolution was verified. The message is being kept on the DLQ for review.`, tone: 'error' });
      await fetchDlqMessagesDirect(false);
    }
  } catch (error) {
    session.state = 'blocked';
    session.turns.push({ role: 'agent', text: `NOT RESOLVED. The action could not be verified: ${error.message}. The message remains under review on the DLQ.`, tone: 'error' });
  }
  renderCaseChat(session, panel, message);
  await refreshCases();
}

async function rejectCaseResolution(session, panel, message) {
  if (session.plan?.action === 'REPLAY_CANDIDATE') {
    const operatorId = window.prompt('Enter your operator name for the audit record:');
    if (!operatorId?.trim()) return;
    try {
      const response = await fetch('/api/guardrails/decide', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ caseId: session.caseId, decision: 'REJECTED', operatorId: operatorId.trim(), reason: 'Operator rejected replay; keep on DLQ.' })
      });
      const result = await response.json();
      if (!response.ok || !result.success) throw new Error(result.error || 'Decision could not be recorded.');
    } catch (error) {
      session.turns.push({ role: 'agent', text: `The rejection could not be recorded: ${error.message}` , tone: 'error' });
    }
  }
  session.turns.push({ role: 'operator', text: 'Reject; keep the message on the DLQ.' });
  session.state = 'blocked';
  session.turns.push({ role: 'agent', text: 'Understood. No MQ action was performed; the message remains on the DLQ for further review.' });
  renderCaseChat(session, panel, message);
}

async function refreshCases() {
  if (!caseList) return;
  try {
    const response = await fetch('/api/cases');
    const result = await response.json();
    caseList.replaceChildren();
    const cases = result.cases || [];
    if (!cases.length) {
      const empty = document.createElement('p');
      empty.className = 'text-muted';
      empty.textContent = 'No agent cases yet. Analyze a DLQ message to start an investigation.';
      caseList.appendChild(empty);
      return;
    }
    cases.forEach(item => {
      const card = document.createElement('article');
      card.className = 'approval-card-item';
      const info = document.createElement('div');
      info.className = 'approval-info';
      const heading = document.createElement('strong');
      heading.textContent = `${item.case_id} · ${item.status} · ${item.reason_name || `MQ ${item.reason_code}`}`;
      const detail = document.createElement('span');
      detail.className = 'text-muted text-sm';
      detail.textContent = `${item.qmgr} / ${item.dlq_name} · ${item.message_id || 'No message ID'} · ${item.failure_class}`;
      const evidence = item.evidence || {};
      const plan = evidence.recoveryPlan || {};
      const state = document.createElement('span');
      state.className = 'text-sm';
      state.textContent = `Proposed: ${plan.action || 'Review'} · Duplicate check: ${plan.duplicateStatus || 'not checked'} · ${plan.blockers?.join(' ') || 'No additional blockers recorded.'}`;
      info.append(heading, detail, state);
      card.appendChild(info);
      const approval = evidence.approval;
      const holdNeedsAck = plan.action === 'HOLD' && !evidence.humanDecision;
      if (approval?.status === 'PENDING_APPROVAL' || holdNeedsAck) {
        const actions = document.createElement('div');
        actions.className = 'approval-action-btn-group';
        const decisions = holdNeedsAck
          ? [{ value: 'APPROVED', label: 'Acknowledge HOLD' }]
          : [{ value: 'APPROVED', label: 'Approve proposal' }, { value: 'REJECTED', label: 'Reject' }];
        decisions.forEach(({ value: decision, label }) => {
          const button = document.createElement('button');
          button.type = 'button';
          button.className = decision === 'APPROVED' ? 'btn btn-primary' : 'btn btn-outline';
          button.textContent = label;
          button.addEventListener('click', async () => {
            const operatorId = window.prompt('Enter your operator name for the audit record (this name is recorded but is not authenticated):');
            if (!operatorId?.trim()) return;
            const reason = window.prompt('Decision note (optional):') || '';
            button.disabled = true;
            try {
              const response = await fetch('/api/guardrails/decide', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ caseId: item.case_id, decision, operatorId: operatorId.trim(), reason })
              });
              const outcome = await response.json();
              if (!response.ok || !outcome.success) throw new Error(outcome.execution?.error || outcome.error || 'Decision failed');
              showToast(outcome.message || `Decision recorded: ${decision}`, 'success');
              await refreshCases();
            } catch (error) {
              showToast(error.message, 'error');
              await refreshCases();
            }
          });
          actions.appendChild(button);
        });
        card.appendChild(actions);
      }
      caseList.appendChild(card);
    });
  } catch (error) {
    caseList.textContent = `Could not load cases: ${error.message}`;
  }
}

if (btnRefreshCases) btnRefreshCases.addEventListener('click', refreshCases);

// 5. Render DLQ Messages Table
function renderTable() {
  const query = (tableFilter ? tableFilter.value : '').toLowerCase().trim();

  const filtered = currentMessages.filter(m => {
    if (!query) return true;
    return (
      (m.msgId && m.msgId.toLowerCase().includes(query)) ||
      (m.targetQueue && m.targetQueue.toLowerCase().includes(query)) ||
      (m.reasonName && m.reasonName.toLowerCase().includes(query)) ||
      (m.payloadText && m.payloadText.toLowerCase().includes(query)) ||
      (m.format && m.format.toLowerCase().includes(query))
    );
  });

  messagesTableBody.innerHTML = '';

  if (filtered.length === 0) {
    emptyState.classList.remove('hidden');
    messagesTable.classList.add('hidden');
    return;
  }

  emptyState.classList.add('hidden');
  messagesTable.classList.remove('hidden');

  filtered.forEach(m => {
    const tr = document.createElement('tr');

    let classBadgeClass = 'badge-warning';
    if (m.failureClass === 'Transient') classBadgeClass = 'badge-info';
    if (m.failureClass === 'Data') classBadgeClass = 'badge-error';

    const msgIdShort = m.msgId ? (m.msgId.length > 20 ? m.msgId.substring(0, 20) + '...' : m.msgId) : '-';
    const reasonDisplay = `${m.reasonCode || ''} ${m.reasonName || ''}`.trim() || 'No Error / 0';
    const payloadPreview = m.payloadText ? (m.payloadText.length > 60 ? m.payloadText.substring(0, 60) + '...' : m.payloadText) : '[Empty/Binary]';

    const msgKey = m.msgId || String(m.index);
    const isExpanded = expandedAnalysisRows.has(msgKey);

    tr.innerHTML = `
      <td>${m.index}</td>
      <td class="font-mono text-sm" title="${m.msgId || ''}">${msgIdShort}</td>
      <td class="highlight font-mono">${m.targetQueue || '-'}</td>
      <td>${m.targetQMgr || '-'}</td>
      <td><span class="badge badge-error font-mono">${reasonDisplay}</span></td>
      <td><span class="badge ${classBadgeClass}">${m.failureClass || 'Direct Put'}</span></td>
      <td class="text-muted text-sm">${m.putDateTime || '-'}</td>
      <td class="font-mono text-sm">${m.format || '-'}</td>
      <td class="font-mono text-sm" style="max-width: 220px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${(m.payloadText || '').replace(/"/g, '&quot;')}">${payloadPreview}</td>
      <td>
        <button type="button" class="btn btn-xs btn-primary btn-analyze-msg" data-key="${msgKey}">
          ${isExpanded ? 'Hide Analysis' : '⚡ Analyze'}
        </button>
      </td>
    `;

    // Dropdown analysis card row for AI Agent results
    const analysisRow = document.createElement('tr');
    analysisRow.className = `analysis-dropdown-row ${isExpanded ? '' : 'hidden'}`;
    const analysisCell = document.createElement('td');
    analysisCell.colSpan = 10;
    const panel = document.createElement('div');
    panel.className = 'message-analysis ai-output-body';
    panel.style.padding = '1.25rem';
    panel.style.background = 'rgba(15, 23, 42, 0.9)';
    panel.style.border = '1px solid rgba(56, 189, 248, 0.25)';
    panel.style.borderRadius = 'var(--radius-sm)';
    panel.style.margin = '0.5rem 0';
    
    // Preserve the conversation when the live DLQ poll rebuilds the table.
    if (isExpanded && chatSessions.has(msgKey)) {
      renderCaseChat(chatSessions.get(msgKey), panel, m);
    } else if (isExpanded && analysisCache.has(msgKey)) {
      panel.innerHTML = renderMarkdown(analysisCache.get(msgKey));
    }

    analysisCell.appendChild(panel);
    analysisRow.appendChild(analysisCell);

    const btnAnalyze = tr.querySelector('.btn-analyze-msg');
    btnAnalyze.addEventListener('click', () => {
      const willExpand = !expandedAnalysisRows.has(msgKey);
      if (willExpand) {
        expandedAnalysisRows.add(msgKey);
        analysisRow.classList.remove('hidden');
        btnAnalyze.textContent = 'Hide Analysis';
        analyzeDlqMessage(m, panel, btnAnalyze);
      } else {
        expandedAnalysisRows.delete(msgKey);
        analysisRow.classList.add('hidden');
        btnAnalyze.textContent = '⚡ Analyze';
      }
    });

    messagesTableBody.append(tr, analysisRow);
  });
}

if (tableFilter) {
  tableFilter.addEventListener('input', renderTable);
}

// 6. Application Startup & 5-Second Periodic Polling
async function initialize() {
  await loadInitialConfig();
  await refreshCases();
  // Fetch immediately on startup
  await fetchDlqMessagesDirect(true);

  // Poll DLQ directly every 5 seconds (Requirement 4)
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(() => {
    fetchDlqMessagesDirect(false);
  }, 5000);
}

initialize();
