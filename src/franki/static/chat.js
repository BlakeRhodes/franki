// Only this signed-in tab holds the visible transcript and pending action.
function setupChat(field, policyRequest) {
  const form = field('chat-form');
  const input = field('chat-input');
  const status = field('chat-status');
  const messages = field('chat-messages');
  const scroll = field('chat-scroll');
  const intro = field('chat-intro');
  const approval = field('chat-approval');
  const fresh = field('chat-new');
  const saved = field('chat-saved');
  const sidebar = field('chat-sidebar');
  const hide = field('chat-hide');
  const shade = field('chat-shade');
  const narrow = window.matchMedia('(max-width: 760px)');
  const list = field('chat-list');
  const listStatus = field('chat-list-status');
  const title = field('chat-title');
  let conversationId, listVersion = 0, openVersion = 0;
  let sharing = false, expanded = true;
  let socket, pending, proposal, countdown;
  let newChat = false;

  function render() {
    input.rows = 1;
    if (input.value) input.rows = Math.min(6, Math.max(1, Math.round(input.scrollHeight / 24)));
    field('chat-send').disabled = !!pending || !!proposal || !input.value.trim();
    field('chat-send').hidden = !!pending;
    field('chat-stop').hidden = !pending;
    fresh.disabled = !!pending || !!proposal || newChat;
    list.inert = saved.disabled = !!pending || !!proposal;
    approval.hidden = !proposal;
    intro.hidden = !!messages.childElementCount;
  }

  function append(name, text, target = messages) {
    const row = document.createElement('div');
    row.className = name === 'You' ? 'chat-user' : 'chat-reply';
    const label = document.createElement('strong');
    label.textContent = name;
    const body = document.createElement('div');
    body.textContent = text;
    row.append(label, body);
    // Keep the beginning of long answers visible and leave readers of older turns in place.
    const following = target === messages && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 50;
    target.append(row);
    if (following && !field('panel-chat').hidden) row.scrollIntoView({block:'nearest'});
    return row;
  }

  function dismiss() {
    clearInterval(countdown);
    proposal = null;
    field('chat-prompt').textContent = field('chat-detail').textContent = '';
    render();
  }

  function update(live) {
    if (!proposal || live?.recording === proposal.recording) return;
    dismiss();
    status.textContent = 'The approval expired or was cancelled.';
  }

  function present(action) {
    proposal = action;
    const choice = field('chat-choice');
    choice.replaceChildren();
    choice.hidden = !action.choices;
    if (action.choices) {
      for (const [value, label] of Object.entries(action.choices)) {
        if (value === 'DENY_ONCE') continue;
        const option = document.createElement('option');
        option.value = value;
        option.textContent = label;
        choice.append(option);
      }
      choice.value = 'ALLOW_ONCE';
    }
    field('chat-prompt').textContent = action.prompt;
    field('chat-detail').textContent = action.tool + '\n' + action.detail;
    const deadline = Date.now() + action.seconds_left * 1000;
    function tick() {
      const seconds = Math.ceil((deadline - Date.now()) / 1000);
      if (seconds <= 0) return update(null);
      field('chat-countdown').textContent = seconds + 's left';
    }
    countdown = setInterval(tick, 1000);
    tick();
  }

  function finish(reply) {
    if (!pending) return;
    const {row, text} = pending;
    pending = null;
    status.textContent = '';
    if (!reply.status && reply.error) {
      // Rejected before processing. Leave the draft available for editing.
      row.remove();
      if (text && !input.value) input.value = text;
      if (!text) close(); // Release a proposal if the host rejected our decision.
    } else {
      newChat = false;
      if (reply.conversation_id) conversationId = reply.conversation_id;
      if (reply.text) append('franki', reply.text);
    }
    if (reply.confirmation) present(reply.confirmation);
    else if (reply.conversation_id) refresh();
    if (reply.error) status.textContent = reply.error;
    else if (reply.status === 'partial') status.textContent = 'Task incomplete. Check the debug log.';
    else if (reply.status === 'superseded') status.textContent = 'Request interrupted.';
    else if (!reply.text) status.textContent = 'No reply received. Check the debug log.';
    render();
  }

  function close() {
    const ws = socket;
    socket = null;
    pending = null;
    dismiss();
    ws?.close();
  }

  async function send(event) {
    if (pending) return;
    cancelOpen();
    const text = event.text;
    if (text) input.value = '';
    const turn = pending = {text, row:append('You', text || (event.approve ? 'Approve' : 'Cancel'))};
    dismiss();
    status.textContent = 'franki is thinking…';
    input.focus();
    scroll.scrollTop = scroll.scrollHeight;
    try {
      if (socket?.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify(event));
        return;
      }
      if (!text) throw new Error('The approval connection closed.');
      const {ticket} = await policyRequest('/chat-ticket', {});
      if (pending !== turn) return;
      const scheme = location.protocol === 'https:' ? 'wss://' : 'ws://';
      const ws = socket = new WebSocket(scheme + location.host + '/chat', ['franki-chat', ticket]);
      ws.onopen = () => {
        if (socket === ws && pending === turn) ws.send(JSON.stringify(event));
      };
      ws.onmessage = message => {
        if (socket === ws) finish(JSON.parse(message.data));
      };
      ws.onclose = () => {
        if (socket !== ws) return;
        if (pending || proposal) status.textContent = 'Chat disconnected. Check the debug log before retrying.';
        close();
      };
    } catch (error) {
      if (turn === pending) finish({error:error.message});
    }
  }

  function decide(approve) {
    if (!proposal) return;
    const event = {confirmation:proposal.recording, approve};
    if (approve && proposal.choices) event.choice = field('chat-choice').value;
    send(event);
  }
  field('chat-approve').onclick = () => decide(true);
  field('chat-decline').onclick = () => decide(false);
  field('chat-stop').onclick = () => {
    close();
    status.textContent = 'Stopped. Commands already running may finish.';
    input.focus();
  };
  fresh.onclick = () => {
    cancelOpen();
    messages.replaceChildren();
    conversationId = null;
    title.textContent = '';
    newChat = true;
    markCurrent();
    status.textContent = 'Your next message starts a new conversation. Saved memory is unchanged.';
    render();
    input.focus();
  };
  function markCurrent() {
    for (const button of list.children) {
      if (button.value === conversationId) button.setAttribute('aria-current', 'true');
      else button.removeAttribute('aria-current');
    }
  }

  function cancelOpen() {
    ++openVersion;
    listStatus.textContent = '';
  }

  function showSidebar(show) {
    const visible = sharing && show;
    sidebar.hidden = !visible;
    saved.hidden = !sharing || visible;
    shade.hidden = !visible || !narrow.matches;
    field('chat-thread').inert = !shade.hidden;
    if (visible) return refresh();
    ++listVersion;
    cancelOpen();
    list.replaceChildren();
  }

  saved.onclick = () => {
    if (!narrow.matches) expanded = true;
    const loading = showSidebar(true);
    hide.focus();
    return loading;
  };
  hide.onclick = shade.onclick = () => {
    if (!narrow.matches) expanded = false;
    showSidebar(false);
    saved.focus();
  };
  sidebar.onkeydown = event => {
    if (event.key === 'Escape') hide.click();
  };
  narrow.addEventListener('change', () => showSidebar(!narrow.matches && expanded));

  async function openChat(id) {
    if (pending || proposal || sidebar.hidden) return;
    const version = ++openVersion;
    ++listVersion;
    listStatus.textContent = 'Opening chat…';
    try {
      const {topic, turns} = await policyRequest('/memory/chat', {id});
      if (version !== openVersion) return;
      const transcript = document.createDocumentFragment();
      for (const turn of turns) {
        if (turn.user_text) append('You', turn.user_text, transcript);
        if (turn.assistant_text) append('franki', turn.assistant_text, transcript);
      }
      conversationId = topic.id;
      title.textContent = topic.title;
      messages.replaceChildren(transcript);
      newChat = false;
      status.textContent = listStatus.textContent = '';
      markCurrent();
      render();
      if (narrow.matches) showSidebar(false);
      scroll.scrollTop = scroll.scrollHeight;
      input.focus();
    } catch (error) {
      if (version === openVersion) listStatus.textContent = error.message;
    }
  }

  async function refresh() {
    if (!sharing || sidebar.hidden) return;
    const version = ++listVersion;
    if (!list.childElementCount) listStatus.textContent = 'Loading chats…';
    try {
      const {chats} = await policyRequest('/memory/chat', {});
      if (version !== listVersion) return;
      listStatus.textContent = chats.length ? '' : 'No saved chats yet. Archived chats are in Memory.';
      const rows = document.createDocumentFragment();
      for (const topic of chats) {
        const button = document.createElement('button');
        button.type = 'button';
        button.value = topic.id;
        const label = document.createElement('span');
        label.textContent = button.title = topic.title;
        if (topic.id === conversationId) title.textContent = topic.title;
        const stamp = document.createElement('small');
        stamp.textContent = new Date(topic.last_active * 1000).toLocaleString(undefined, {
          month:'short', day:'numeric', hour:'numeric', minute:'2-digit'
        });
        button.append(label, stamp);
        button.onclick = () => openChat(topic.id);
        rows.append(button);
      }
      list.replaceChildren(rows);
      markCurrent();
    } catch (error) {
      if (version !== listVersion) return;
      list.replaceChildren();
      listStatus.textContent = error.message;
    }
  }
  input.oninput = render;
  input.onkeydown = event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!event.repeat && !field('chat-send').disabled) form.requestSubmit();
    }
  };
  form.onsubmit = event => {
    event.preventDefault();
    const text = input.value.trim();
    if (text && !proposal && !pending) {
      const event = {text};
      if (newChat) event.new_chat = true;
      else if (conversationId) event.conversation_id = conversationId;
      send(event);
    }
  };
  window.addEventListener('pagehide', close);
  function configure(settings) {
    const changed = sharing !== settings.share_memory;
    sharing = settings.share_memory;
    if (changed) showSidebar(!narrow.matches && expanded);
    else refresh();
    field('chat-model').textContent = settings.ready
      ? settings.model + (settings.share_memory ? '' : ' · Memory sharing off')
      : 'Choose a reply model in franki configuration';
  }
  return {close, configure, update, refresh, get proposal() { return proposal; }};
}
