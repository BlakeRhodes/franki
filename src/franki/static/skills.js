function setupSkills(field, request) {
  const get = id => field('skill-' + id);
  const api = (action, data = {}) => request('/skills', {action, ...data});
  const panel = field('panel-skills');
  let busy = false;
  const run = async (work, status = '') => {
    if (busy) return;
    busy = true;
    get('message').textContent = status;
    try {
      await work();
    } catch (error) {
      get('message').textContent = error.message;
      get('message').focus();
    } finally {
      busy = false;
    }
  };
  function element(tag, text) {
    const el = document.createElement(tag);
    el.textContent = text;
    return el;
  }
  function button(text, handler) {
    const el = element('button', text);
    el.type = 'button';
    el.onclick = handler;
    return el;
  }
  function browse() {
    get('review').hidden = true;
    get('browse').hidden = false;
    get('content').textContent = '';
    get('install').onclick = get('path').onchange = null;
    get('query').focus();
  }
  function access(skill) {
    const form = get('access');
    form.hidden = !!skill.preview;
    if (skill.preview) return;
    const trust = get('trust');
    trust.value = skill.trust === 'unreviewed' ? '' : skill.trust;
    const choices = Object.entries(skill.options || {}).map(([value, title]) => {
      const input = element('input', '');
      input.type = 'checkbox';
      input.value = value;
      input.checked = skill.grants.includes(value);
      const label = element('label', '');
      label.className = 'checkbox';
      label.append(input, element('span', title));
      return {input, label, title, external:value.startsWith('mcp:')};
    });
    const tools = choices.filter(item => item.external);
    get('grants').replaceChildren(...choices.filter(item => !item.external).map(item => item.label));
    get('tools').replaceChildren(...tools.map(item => item.label));
    get('external').hidden = !tools.length;
    get('external').open = false;
    get('filter').value = '';
    get('filter').oninput = () => {
      const q = get('filter').value.toLowerCase().trim();
      for (const item of tools) item.label.hidden = !item.title.toLowerCase().includes(q);
    };
    const selected = () => choices.filter(item => item.input.checked).map(item => item.input.value);
    function update() {
      const inactive = !trust.value || trust.value === 'disabled';
      get('save').disabled = !trust.value;
      get('risk').hidden = inactive || !selected().includes('computer');
      for (const {input} of choices) input.disabled = inactive;
      const count = tools.filter(item => item.input.checked).length;
      get('external-label').textContent = 'MCP tools · ' + count + ' of ' + tools.length + ' selected';
    }
    form.onchange = update;
    update();
    form.onsubmit = event => {
      event.preventDefault();
      if (!trust.value) return;
      return run(async () => {
        const result = await api('review', {name:skill.name, version:skill.version,
          review:skill.review, trust:trust.value, grants:trust.value === 'disabled' ? [] : selected()});
        browse();
        await list();
        get('message').textContent = result.message;
      });
    };
  }
  function inspection(skill) {
    const findings = skill.findings || [];
    get('scan').textContent = findings.length ? 'Local scan · ' + findings.length + ' flags' : 'Local scan · no flags found';
    get('findings').replaceChildren(...findings.map(text => element('li', text)));
    get('changes').textContent = skill.changed ?
      'Files changed. Previous permissions are suspended. Review these files before reactivating. ' + skill.changes.join(', ') : '';
    const provider = skill.provider === 'openai' ? 'OpenAI' : 'Ollama';
    get('ai-notice').textContent = 'Scans can miss risks. AI review sends up to 12,000 characters of package text to ' + provider + ' without tools or chat history.';
    get('assessment').textContent = '';
    get('ai').onclick = () => run(async () => {
      get('assessment').textContent = 'Reviewing…';
      try {
        const data = await api('ai', {provider:skill.provider, ...(skill.preview ? {preview:skill.preview} : {name:skill.name, version:skill.version})});
        get('assessment').textContent = 'AI review · ' + data.risk + ' risk' +
          (data.partial ? ' · partial package' : '') + ' — ' + data.summary;
      } catch (error) {
        get('assessment').textContent = error.message;
      }
    });
  }
  function review(skill) {
    const {name, source, files, preview, markdown} = skill;
    get('message').textContent = '';
    get('browse').hidden = true;
    get('review').hidden = false;
    get('name').textContent = name;
    get('source').textContent = [source, skill.origin, skill.installed && 'Installed ' + new Date(skill.installed).toLocaleString(),
      skill.commit && 'Commit ' + skill.commit].filter(Boolean).join(' · ');
    inspection(skill);
    access(skill);
    get('install').hidden = get('warning').hidden = !preview;
    const select = get('path');
    select.replaceChildren(...files.map(file => new Option(file, file)));
    select.value = 'SKILL.md';
    const show = text => {
      get('content').textContent = text;
      get('content').scrollTop = 0;
    };
    show(markdown);
    select.onchange = () => run(async () => {
      select.disabled = true;
      show('Loading…');
      try {
        const path = select.value;
        show(path === 'SKILL.md' ? markdown :
          (await api('read', preview ? {preview, path} : {name, path, version:skill.version})).text);
      } catch (error) {
        show(error.message);
      } finally {
        select.disabled = false;
      }
    });
    get('install').onclick = () => run(async () => {
      const result = await api('install', {preview});
      browse();
      clearResults();
      await list();
      get('message').textContent = result.message;
    }, 'Installing…');
    get('back').focus();
    panel.scrollIntoView({block: 'nearest'});
  }
  function preview(data) {
    return run(async () => review(await api('preview', data)), 'Reading package…');
  }
  function row(skill, online) {
    const line = element('div', '');
    line.className = 'skill-line skill-item';
    const info = element('div', '');
    info.append(element('strong', skill.name));
    if (online) info.append(element('small', skill.repository));
    else {
      info.append(element('small', skill.changed ? 'Changed · suspended' : skill.trust),
        element('p', skill.description), element('code', '/skill ' + skill.name));
    }
    line.append(info);
    if (online) line.append(button('Review', () => preview({url: skill.url})));
    else line.append(button(skill.enabled ? 'Manage' : 'Review',
      () => run(async () => review(await api('view', {name:skill.name})))));
    return line;
  }
  async function list() {
    const data = await api('list');
    get('privacy').hidden = data.share_files;
    get('list').replaceChildren(...data.skills.map(skill => row(skill, false)));
    if (!data.skills.length) {
      get('list').textContent = 'No skills installed yet. Try searching for “csv” or ask franki to “Find skills for CSV”.';
    }
  }
  function clearResults() {
    get('found').hidden = true;
    get('results').replaceChildren();
    get('query').value = '';
  }
  get('search').onsubmit = event => {
    event.preventDefault();
    const query = get('query').value.trim();
    if (/^https?:/i.test(query)) return preview({url:query});
    run(async () => {
      get('found').hidden = true;
      const {results} = await api('search', {query});
      get('message').textContent = '';
      get('found').hidden = false;
      get('results').replaceChildren(...results.map(skill => row(skill, true)));
      if (!results.length) get('results').textContent = 'No matches. Try a different search.';
    }, 'Searching skills.sh…');
  };
  get('upload').onclick = () => get('file').click();
  get('file').onchange = () => run(async () => {
    const file = get('file').files[0];
    get('file').value = '';
    if (!file) return;
    if (file.size > 65536) throw new Error('SKILL.md exceeds 64 KiB.');
    const markdown = new TextDecoder('utf-8', {fatal:true}).decode(await file.arrayBuffer());
    review(await api('preview', {markdown}));
  });
  get('clear').onclick = clearResults;
  get('back').onclick = () => run(browse);
  const refresh = () => run(list);
  get('refresh').onclick = refresh;
  return {refresh};
}
