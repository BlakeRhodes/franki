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
  let socket, pending, proposal, countdown;
  let newChat = false;

  function render() {
    input.rows = 1;
    if (input.value) input.rows = Math.min(6, Math.max(1, Math.round(input.scrollHeight / 24)));
    field('chat-send').disabled = !!pending || !!proposal || !input.value.trim();
    field('chat-send').hidden = !!pending;
    field('chat-stop').hidden = !pending;
    fresh.disabled = !!pending || !!proposal || newChat;
    approval.hidden = !proposal;
    intro.hidden = !!messages.childElementCount;
  }

  function append(name, text) {
    const row = document.createElement('div');
    row.className = name === 'You' ? 'chat-user' : 'chat-reply';
    const label = document.createElement('strong');
    label.textContent = name;
    const body = document.createElement('div');
    body.textContent = text;
    row.append(label, body);
    // Keep the beginning of long answers visible and leave readers of older turns in place.
    const following = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 50;
    messages.append(row);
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
      if (reply.text) append('Franki', reply.text);
    }
    if (reply.confirmation) present(reply.confirmation);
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
    const text = event.text;
    if (text) input.value = '';
    const turn = pending = {text, row:append('You', text || (event.approve ? 'Approve' : 'Cancel'))};
    dismiss();
    status.textContent = 'Franki is thinking…';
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
    if (proposal) send({confirmation:proposal.recording, approve});
  }
  field('chat-approve').onclick = () => decide(true);
  field('chat-decline').onclick = () => decide(false);
  field('chat-stop').onclick = () => {
    close();
    status.textContent = 'Stopped. Commands already running may finish.';
    input.focus();
  };
  fresh.onclick = () => {
    messages.replaceChildren();
    newChat = true;
    status.textContent = 'Your next message starts a new conversation. Saved memory is unchanged.';
    render();
    input.focus();
  };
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
    if (text && !proposal && !pending) send(newChat ? {text, new_chat:true} : {text});
  };
  window.addEventListener('pagehide', close);
  function configure(settings) {
    field('chat-model').textContent = settings.ready
      ? settings.model + (settings.share_memory ? '' : ' · Memory sharing off')
      : 'Choose a reply model in Franki configuration';
  }
  return {close, configure, update, get proposal() { return proposal; }};
}
