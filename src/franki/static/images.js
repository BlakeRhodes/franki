// Image requests need the same in-memory session as the rest of the console.
function setupImages(field, api, request) {
  const gallery = field('image-gallery');
  const status = field('image-status');
  const dialog = field('image-preview');
  const form = field('config-images');
  const controls = form.elements;
  const notice = field('image-settings-status');
  const input = field('image-files');
  const strip = field('chat-images');
  const draft = [];
  let version = 0, preview, fullUrl, offset, uploads = 0, sharing = false;

  async function blob(id, thumbnail = false) {
    const response = await api('/images/' + id + (thumbnail ? '?thumbnail=1' : ''));
    if (!response.ok) throw new Error('Image unavailable.');
    return URL.createObjectURL(await response.blob());
  }

  function tile(item, remove = false) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'image-tile';
    button.dataset.image = item.id;
    const img = document.createElement('img');
    img.alt = remove ? 'Remove attachment' : 'Open full image';
    button.append(img);
    if (remove) button.append(' ×');
    button.onclick = () => remove ? detach(item.id) : show(item);
    blob(item.id, true).then(url => {
      img.onload = img.onerror = () => URL.revokeObjectURL(url);
      img.src = url;
    }).catch(() => { img.alt = 'Image unavailable'; });
    return button;
  }

  function inline(target, ids) {
    for (const id of ids || []) target.append(tile({id}));
  }

  function detach(id) {
    const index = draft.indexOf(id);
    if (index !== -1) draft.splice(index, 1);
    strip.querySelector('[data-image="' + id + '"]')?.remove();
  }

  function attach(id) {
    if (!sharing) throw new Error('Enable file sharing to attach images.');
    if (draft.includes(id)) return;
    if (draft.length >= 4) throw new Error('Attach up to four images per message.');
    draft.push(id);
    strip.append(tile({id}, true));
  }

  async function upload(files) {
    const info = field('chat-status');
    if (uploads || !files.length) return;
    if (!field('chat-stop').hidden || !field('chat-approval').hidden) {
      info.textContent = 'Finish the current request before attaching images.';
      return;
    }
    if (!sharing) { info.textContent = 'Enable file sharing to attach images.'; return; }
    if (files.length + draft.length > 4) { info.textContent = 'Attach up to four images.'; return; }
    uploads++;
    info.textContent = 'Saving to Images…';
    try {
      for (const file of files) {
        if (file.size > 12 * 1024 ** 2) throw new Error('Choose images up to 12 MiB each.');
        const data = await readJson(await api('/images/upload', {method:'PUT', body:file}));
        attach(data.id);
      }
      info.textContent = 'Saved in Images. Removing an attachment keeps the gallery copy.';
    } catch (error) { info.textContent = error.message; }
    finally { uploads--; }
  }
  field('image-attach').onclick = () => input.click();
  input.onchange = () => { upload([...input.files]); input.value = ''; };
  field('chat-input').onpaste = event => {
    if (event.clipboardData.files.length) {
      event.preventDefault();
      upload([...event.clipboardData.files]);
    }
  };
  const thread = field('chat-thread');
  thread.ondragover = event => event.preventDefault();
  thread.ondrop = event => {
    event.preventDefault();
    upload([...event.dataTransfer.files]);
  };

  async function refresh(more = false) {
    const check = ++version;
    if (!more) { offset = 0; gallery.replaceChildren(); }
    status.textContent = 'Loading images…';
    field('image-more').hidden = true;
    try {
      const data = await request('/images/gallery', {kind:field('image-filter').value,offset});
      if (check !== version) return;
      for (const item of data.images) {
        const button = tile(item);
        const caption = document.createElement('span');
        caption.textContent = item.model || 'Upload';
        button.append(caption);
        gallery.append(button);
      }
      offset += data.images.length;
      field('image-more').hidden = !data.more;
      status.textContent = offset ? '' : 'No images here yet.';
    } catch (error) { status.textContent = error.message; }
  }

  function release() {
    preview = null;
    if (fullUrl) URL.revokeObjectURL(fullUrl);
    fullUrl = null;
    field('image-full').removeAttribute('src');
    field('image-download').removeAttribute('href');
  }
  async function show(item) {
    release();
    preview = item;
    const error = field('image-error');
    error.textContent = 'Loading full image…';
    field('image-caption').textContent = '';
    field('image-description').textContent = '';
    field('image-links').replaceChildren();
    dialog.showModal();
    try {
      const details = item.conversations ? item : await request('/images/details',{id:item.id});
      if (preview !== item) return;
      Object.assign(item, details);
    } catch (e) { error.textContent = e.message; return; }
    field('image-caption').textContent = [item.model || 'Image', item.width && item.width + ' × ' + item.height,
      item.seed != null && 'Seed ' + item.seed].filter(Boolean).join(' · ');
    field('image-description').textContent = item.prompt || '';
    const links = field('image-links');
    links.replaceChildren();
    for (const topic of item.conversations || []) {
      const button = document.createElement('button');
      button.textContent = 'Conversation · ' + topic.title;
      button.onclick = async () => {
        try {
          const data = await request('/memory/thread',{id:topic.id});
          const transcript = document.createElement('pre');
          transcript.textContent = data.exchanges?.map(turn => turn.content).join('\n\n') || 'No saved messages.';
          button.replaceWith(transcript);
        } catch (e) { error.textContent = e.message; }
      };
      links.append(button);
    }
    try {
      const url = await blob(item.id);
      if (preview !== item) return URL.revokeObjectURL(url);
      fullUrl = field('image-full').src = field('image-download').href = url;
      field('image-download').download = item.id + (item.format ? '.' + item.format.toLowerCase() : '');
      error.textContent = '';
    } catch (e) { error.textContent = e.message; }
  }
  dialog.onclose = release;
  field('image-close').onclick = () => dialog.close();
  field('image-reuse').onclick = () => {
    try {
      attach(preview.id);
      dialog.close();
      selectTab(field('tab-chat'));
      field('chat-input').focus();
    } catch (error) { field('image-error').textContent = error.message; }
  };
  field('image-delete').onclick = async () => {
    if (!confirm('Permanently delete this image, its thumbnail and all conversation links?')) return;
    const id = preview.id;
    try {
      await request('/images/delete',{id,confirm:true});
      detach(id);
      for (const node of document.querySelectorAll('[data-image="' + id + '"]')) node.remove();
      dialog.close();
      refresh();
    } catch (error) { field('image-error').textContent = error.message; }
  };
  field('image-filter').onchange = field('image-refresh').onclick = () => refresh();
  field('image-more').onclick = () => refresh(true);

  function display() {
    const engine = controls.engine.value;
    field('image-local').hidden = engine !== 'stable-diffusion.cpp';
    field('image-compatible').hidden = engine !== 'compatible';
    field('image-openai').hidden = engine !== 'openai';
    field('image-quality').hidden = engine === 'compatible';
    controls.size.lastElementChild.disabled = engine === 'openai';
    if (engine === 'openai' && controls.size.value === '512x512') controls.size.value = '1024x1024';
  }
  controls.engine.onchange = display;
  controls.profile.onchange = () => {
    field('image-assets').hidden = true;
    for (const key of ['diffusion','encoder','vae']) controls[key].value = '';
  };

  async function configure(values = {}) {
    try {
      const {settings,devices,profiles} = await request('/images/settings',values);
      controls.profile.replaceChildren(...profiles.map(p => new Option(p,p)));
      controls.device.replaceChildren(new Option('Automatic','auto'),new Option('CPU','cpu'),
        ...devices.map(i => new Option('GPU ' + i,i)));
      if (!['cpu','auto',...devices].includes(settings.device)) controls.device.add(new Option('Unavailable GPU ' + settings.device,settings.device));
      for (const [name,value] of Object.entries(settings)) {
        if (name === 'token_set') continue;
        controls[name][typeof value === 'boolean' ? 'checked' : 'value'] = value ?? '';
      }
      controls.token.value = '';
      controls.clear_token.checked = false;
      controls.token.placeholder = settings.token_set ? 'Saved · leave blank to keep' : '';
      display();
      if (Object.keys(values).length) notice.textContent = 'Image settings saved.';
    } catch (error) { notice.textContent = error.message; }
  }
  form.onsubmit = event => {
    event.preventDefault();
    const values = {};
    for (const c of controls) {
      if (!c.name || (c.name === 'token' && !c.value)) continue;
      values[c.name] = c.type === 'checkbox' ? c.checked : c.value.trim();
    }
    values.seed = values.seed === '' ? null : Number(values.seed);
    configure(values);
  };

  for (const action of ['manage','install','check','test']) {
    const button = field('image-' + action);
    button.onclick = async () => {
      if (action === 'test' && !confirm('Generate one image using the saved engine? Remote generation may incur charges.')) return;
      button.disabled = true;
      notice.textContent = action === 'install' ? 'Downloading and verifying assets…' : 'Working…';
      try {
        const profile = controls.profile.value;
        const data = await request('/images/' + (action === 'manage' ? 'manifest' : action),{profile,confirm:true});
        if (data.files) {
          const gb = bytes => (bytes / 1e9).toFixed(2) + ' GB';
          field('image-assets').hidden = controls.profile.value !== profile;
          field('image-manifest').textContent = data.files.map(f =>
            f.name + ' · ' + gb(f.bytes) + (f.cached ? ' cached' : '') + '\n' + f.license
          ).join('\n\n') + '\n\n' + gb(data.required) + ' needed · ' + gb(data.free) + ' free';
          notice.textContent = action === 'install' ? 'Verified image assets.' : '';
        } else if (data.id) {
          const result = field('image-test-result');
          result.replaceChildren(tile(data));
          notice.textContent = 'Test image saved in Images.';
        } else notice.textContent = data.message;
      } catch (error) { notice.textContent = error.message; }
      finally { button.disabled = false; }
    };
  }
  return {inline,refresh,configure,attach,clear:() => draft.slice().forEach(detach),
    get ids() { return draft.slice(); }, get busy() { return !!uploads; },
    share(allowed) {
      sharing = allowed;
      field('image-attach').disabled = !allowed;
      if (!allowed) draft.slice().forEach(detach);
    }};
}
