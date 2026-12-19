import { html, useState, useEffect, api, fail, toast, useApp, Icon, usePickFolder, n0 } from './ui.js';

export function Settings() {
  const { status, refresh, startJob, running, jobTick } = useApp();
  const [data, setData] = useState(null);
  const [folders, setFolders] = useState([]);
  const [local, setLocal] = useState(null);
  const [usage, setUsage] = useState(null);
  const [pickFolder, folderDlg] = usePickFolder();

  const load = () => {
    api('/settings').then(setData).catch(fail);
    api('/folders').then(setFolders).catch(fail);
    api('/usage').then(setUsage).catch(() => {});
  };
  useEffect(() => { load(); }, [jobTick]);
  useEffect(() => { api('/models/local').then(setLocal).catch(() => {}); }, []);
  if (!data) return null;
  const s = data.settings;

  const save = async (next, quiet) => {
    try {
      const r = await api('/settings', { method: 'PUT', body: next });
      setData({ ...data, settings: next });
      refresh();
      if (!quiet) toast('已儲存。');
      return r;
    } catch (e) { fail(e); }
  };
  const upd = (section, patch, quiet = true) => save({ ...s, [section]: { ...s[section], ...patch } }, quiet);

  const addFolder = async () => {
    const path = await pickFolder('加入相片資料夾', '加入這個資料夾');
    if (!path) return;
    try { await api('/folders', { body: { path } }); load(); refresh(); toast('已加入。按「開始分析」來處理裡面的照片。'); } catch (e) { fail(e); }
  };
  const removeFolder = async (f) => {
    if (!window.confirm(`從 PhotoSift 移除「${f.path}」？\n只會清掉這個資料夾的分析結果，磁碟上的照片不會被刪除。`)) return;
    try { await api('/folders/' + f.id, { method: 'DELETE' }); load(); refresh(); } catch (e) { fail(e); }
  };

  return html`<div class="page" style="max-width:980px">
    <div class="page-head"><h1>設定</h1></div>
    <div class="stack gap-l">

      <div class="card stack">
        <div class="row"><div class="grow"><h2>相片資料夾</h2>
          <div class="sub">可以加入多個資料夾，子資料夾會一併掃描。PhotoSift 只讀取，不會搬動、修改或刪除你的檔案；只有「整理 → 清理」在你確認後會把勾選的照片移到垃圾桶。</div></div>
          <button class="btn" onClick=${addFolder}><${Icon} name="folder" size=${14} /> 加入資料夾</button>
          <button class="btn primary" disabled=${running || !folders.length} onClick=${() => startJob('/analyze')}><${Icon} name="play" size=${14} /> 開始分析</button></div>
        ${folders.length > 0 && html`<table><tbody>${folders.map((f) => html`<tr>
          <td><span class="mono">${f.path}</span>${!f.exists ? html` <span class="chip bad">找不到</span>` : ''}</td>
          <td class="num muted" style="white-space:nowrap">${n0(f.photos)} 張</td>
          <td style="width:40px"><button class="btn ghost sm danger" title="移除" onClick=${() => removeFolder(f)}><${Icon} name="trash" size=${14} /></button></td></tr>`)}</tbody></table>`}
        <p class="small muted">支援 JPEG、HEIC、PNG、TIFF 與常見的 RAW 格式。同名的 RAW 和 JPEG 會視為同一張。</p>
      </div>

      <${LocalCard} s=${s.local} local=${local} upd=${upd} reload=${() => api('/models/local').then(setLocal).catch(fail)} />
      <${CloudCard} s=${s.cloud} keys=${data.keys} providers=${data.providers} data=${data} upd=${upd} reload=${load} />
      <${PanelCard} s=${s.cloud} data=${data} upd=${upd} reload=${load} />

      <div class="card stack">
        <div><h2>分組與瑕疵判定</h2><div class="sub">調整後按「套用」會重新分組，不需要重新分析照片。</div></div>
        <${AnalysisForm} a=${s.analysis} disabled=${running} onApply=${async (a) => {
          const r = await save({ ...s, analysis: a }, true);
          if (r && status.analysed) startJob('/regroup'); else if (r) toast('已儲存。');
        }} />
      </div>

      <div class="card stack">
        <div><h2>外部模型用量</h2><div class="sub">每一次呼叫外部模型都有紀錄。</div></div>
        ${usage && usage.models.length
          ? html`<table><thead><tr><th>模型</th><th>呼叫次數</th><th>照片張次</th><th>輸入 tokens</th><th>輸出 tokens</th>${usage.models[0].cost != null ? html`<th>估計費用</th>` : ''}</tr></thead>
              <tbody>${usage.models.map((m) => html`<tr><td>${m.model}</td><td class="num">${m.calls}</td><td class="num">${m.images}</td>
                <td class="num">${n0(m.i)}</td><td class="num">${n0(m.o)}</td>${m.cost != null ? html`<td class="num">US$ ${m.cost}</td>` : ''}</tr>`)}</tbody></table>`
          : html`<p class="muted">還沒有呼叫過外部模型。</p>`}
        <div class="row wrap">
          <div class="field" style="width:190px"><span>輸入單價（美元 / 百萬 tokens）</span><input type="number" step="0.01" min="0" value=${s.cloud.price_in} onChange=${(e) => upd('cloud', { price_in: +e.target.value || 0 }).then(load)} /></div>
          <div class="field" style="width:190px"><span>輸出單價（美元 / 百萬 tokens）</span><input type="number" step="0.01" min="0" value=${s.cloud.price_out} onChange=${(e) => upd('cloud', { price_out: +e.target.value || 0 }).then(load)} /></div>
          <span class="small muted" style="align-self:flex-end;padding-bottom:7px">填入你所用模型的定價，才會顯示估計費用。</span></div>
      </div>

      <p class="small faint">分析結果與縮圖存放在：<span class="mono">${status ? status.home : ''}</span></p>
    </div>
    ${folderDlg}
  </div>`;
}

function LocalCard({ s, local, upd, reload }) {
  const vision = local ? local.models.filter((m) => m.vision) : [];
  const rec = local ? local.recommended : null;
  const installed = (name) => local && local.models.some((m) => m.name === name);
  const opt = (m) => html`<option value=${m.name}>${m.name}${m.size_gb ? `（${m.size_gb} GB）` : ''}</option>`;
  return html`<div class="card stack">
    <div class="row"><div class="grow"><h2>地端模型 <span class="chip local">在這台電腦上執行</span></h2>
      <div class="sub">負責為照片寫描述、打標籤，以及比賽的初選評審。照片不會離開電腦，也不花 token。</div></div>
      <button class="btn sm" onClick=${reload}>重新偵測</button></div>
    ${local && html`<div class="note ${local.ok ? 'local' : 'bad'}">
      ${local.ok ? html`已連線，找到 ${vision.length} 個可以看圖的模型。目前標註用 <b>${local.model}</b>，評審用 <b>${local.judge}</b>。` : local.error}
      ${local.ok && !local.judge_ok ? html`<br />評審模型 ${local.judge} 還沒有安裝。` : ''}</div>`}
    <div class="row wrap top">
      <div class="field" style="width:260px"><span>標註模型（處理大量照片，速度優先）</span>
        <select value=${s.model} onChange=${(e) => upd('local', { model: e.target.value }).then(reload)}>
          <option value="">自動選擇</option>${vision.map(opt)}
          ${s.model && !installed(s.model) ? html`<option value=${s.model}>${s.model}（未安裝）</option>` : ''}</select></div>
      <div class="field" style="width:260px"><span>評審模型（比賽初選，判斷力優先）</span>
        <select value=${s.judge_model} onChange=${(e) => upd('local', { judge_model: e.target.value }).then(reload)}>
          <option value="">與標註模型相同</option>${vision.map(opt)}
          ${s.judge_model && !installed(s.judge_model) ? html`<option value=${s.judge_model}>${s.judge_model}（未安裝）</option>` : ''}</select></div>
    </div>
    ${rec && html`<div class="small muted">這台電腦有 ${local.ram_gb} GB 記憶體，建議標註用 <code>${rec.annotator}</code>${installed(rec.annotator) ? '（已安裝）' : ''}，
      評審用 <code>${rec.judge}</code>${installed(rec.judge) ? '（已安裝）' : ''}。
      ${!installed(rec.annotator) || !installed(rec.judge) ? html`在終端機執行下面的指令下載，完成後按「重新偵測」：
        <div class="mono" style="margin-top:6px;line-height:1.9">${[...new Set([rec.annotator, rec.judge])].filter((m) => !installed(m)).map((m) => html`<div><code>ollama pull ${m}</code></div>`)}</div>` : ''}</div>`}
    <details><summary class="muted" style="cursor:pointer">進階</summary>
      <div class="row wrap top" style="margin-top:10px">
        <div class="field" style="width:150px"><span>服務類型</span>
          <select value=${s.api} onChange=${(e) => upd('local', { api: e.target.value, base_url: e.target.value === 'openai' ? 'http://localhost:1234' : 'http://localhost:11434' }).then(reload)}>
            <option value="ollama">Ollama</option><option value="openai">LM Studio 或其他 OpenAI 相容服務</option></select></div>
        <div class="field" style="width:260px"><span>服務位址</span>
          <input type="text" class="mono" value=${s.base_url} onChange=${(e) => upd('local', { base_url: e.target.value.trim() }).then(reload)} /></div>
        <div class="field" style="width:170px"><span>送給模型的圖片長邊（px）</span>
          <input type="number" min="336" max="2048" step="16" value=${s.image_px} onChange=${(e) => upd('local', { image_px: Math.max(336, +e.target.value || 896) })} /></div>
      </div></details>
  </div>`;
}

// The command-line tools, by the key their settings are kept under: a provider's own tool, or "agy".
const CLI = {
  claude: { tool: 'Claude Code', cmd: 'claude', plan: 'Claude 訂閱',
    login: '在終端機執行 claude，輸入 /login 用訂閱帳號登入' },
  openai: { tool: 'Codex CLI', cmd: 'codex', plan: 'ChatGPT 訂閱',
    login: '在終端機執行 codex login，選擇用 ChatGPT 帳號登入' },
  gemini: { tool: 'Gemini CLI', cmd: 'gemini', plan: 'Gemini CLI',
    login: '在終端機執行 gemini 完成登入，或設定 GEMINI_API_KEY 環境變數' },
  agy: { tool: 'Antigravity CLI', cmd: 'agy', plan: 'Google AI 訂閱',
    login: '在終端機執行 agy，用訂閱 Google AI Pro 或 Ultra 的那個 Google 帳號登入一次',
    install: '可以用 brew install --cask antigravity-cli 安裝' },
};
const toolKey = (provider, access) => (access === 'agy' ? 'agy' : provider);
const accessLabel = (provider, access) => (access === 'api' ? 'API key' : `${CLI[toolKey(provider, access)].plan}`);
const EFFORT_ZH = { low: 'low（最省）', medium: 'medium', high: 'high', xhigh: 'xhigh', max: 'max（最貴）' };

function EffortSelect({ levels, value, onChange }) {
  if (!levels || !levels.length) return html`<select disabled><option>這條路不能指定</option></select>`;
  return html`<select value=${value || ''} onChange=${(e) => onChange(e.target.value)}>
    <option value="">供應商的預設</option>${levels.map((l) => html`<option value=${l}>${EFFORT_ZH[l] || l}</option>`)}</select>`;
}

// A model chosen from the candidates, or typed in. `live` are names the vendor listed just now.
function ModelPicker({ options, live, value, onChange, allowDefault, retired }) {
  const gone = value && (retired || {})[value];
  const all = [...(options || []), ...(live || []).filter((m) => !(options || []).some((o) => o.id === m)).map((m) => ({ id: m, note: '' }))];
  const [typing, setTyping] = useState(false);
  const known = value ? all.some((o) => o.id === value) : true;
  const custom = typing || !known;
  const pick = (v) => { if (v === '__custom') setTyping(true); else { setTyping(false); onChange(v); } };
  return html`<div class="stack gap-s"><div class="row gap-s" style="align-items:stretch">
    <select style="flex:1;min-width:0" value=${custom ? '__custom' : value || ''} onChange=${(e) => pick(e.target.value)}>
      ${allowDefault ? html`<option value="">工具的預設</option>` : !value ? html`<option value="">請選擇模型</option>` : ''}
      ${all.map((o) => html`<option value=${o.id}>${o.id}${o.note ? `　${o.note}` : ''}</option>`)}
      <option value="__custom">自己輸入…</option></select>
    ${custom && html`<input type="text" class="mono" style="flex:1;min-width:0" value=${value || ''} placeholder="模型名稱"
      onChange=${(e) => onChange(e.target.value.trim())} />`}
  </div>
  ${gone && html`<div class="note bad small">${gone.what}
    <button class="btn sm" style="margin-left:8px" onClick=${() => { setTyping(false); onChange(gone.use); }}>改用 ${gone.use}</button></div>`}</div>`;
}

function testToast(r, who) {
  const head = `${who || ''}連線成功：${r.model}，花了 ${r.seconds} 秒、${n0(r.tokens)} tokens。`;
  if (r.image_ok === false) toast(`${head}但它沒有看出測試圖是紅色的（回答是「${r.answer.colour}」），代表它沒有真的看到圖片，這條路目前不能用來評照片。`, 'err');
  else toast(`${head}它看到了那張紅色的測試圖。`);
}

function CloudCard({ s, keys, providers, data, upd, reload }) {
  const { refresh } = useApp();
  const [key, setKey] = useState('');
  const [live, setLive] = useState({});
  const [busy, setBusy] = useState('');
  const [cli, setCli] = useState(null);
  const p = s.provider;
  const ways = data.access[p] || ['api'];
  const access = ways.includes((s.access || {})[p]) ? s.access[p] : 'api';
  const viaCli = access !== 'api';
  const tool = toolKey(p, access);
  const T = CLI[tool];
  const way = `${p}/${access}`;
  const src = keys[p];
  const srcText = { env: '來自環境變數', keychain: '存在系統鑰匙圈', file: '存在本機設定檔' };

  const checkCli = () => { setCli(null); api('/cli/' + tool).then(setCli).catch(() => setCli({ found: null, detail: '無法檢查。' })); };
  useEffect(() => { if (viaCli) checkCli(); }, [tool, viaCli, (s.cli_paths || {})[tool]]);

  const saveKey = async (value) => {
    try {
      await api('/keys', { body: { provider: p, key: value } });
      setKey(''); reload(); refresh(); toast(value ? 'API key 已儲存。' : 'API key 已移除。');
    } catch (e) { fail(e); }
  };
  const list = async () => {
    setBusy('list');
    try {
      const d = await api(`/models/cloud/${p}?access=${access}`);
      setLive({ ...live, [way]: d.models });
      toast(d.models.length ? `${providers[p]} 現在列出 ${d.models.length} 個模型，已加進選單。` : '這條路沒有辦法列出模型，選單裡是整理好的備選，也可以自己輸入。');
    } catch (e) { fail(e); }
    setBusy('');
  };
  const test = async () => {
    setBusy('test');
    try { testToast(await api('/cloud/test', { method: 'POST' })); } catch (e) { fail(e); }
    setBusy('');
  };
  const model = viaCli ? (s.cli_models || {})[tool] || '' : s.models[p] || '';
  const setModel = (v) => (viaCli ? upd('cloud', { cli_models: { ...s.cli_models, [tool]: v } }) : upd('cloud', { models: { ...s.models, [p]: v } })).then(reload);
  const sug = data.suggested[p] || {};
  const modelField = html`<div class="field" style="width:420px"><span>${providers[p]} 模型${viaCli ? `（${T.tool}）` : ''}</span>
    <${ModelPicker} options=${data.models[way]} live=${live[way]} value=${model} onChange=${setModel} allowDefault=${viaCli} retired=${data.retired} /></div>
    <button class="btn" style="margin-top:23px" disabled=${!!busy} title="向供應商查詢現在可用的模型，加進選單" onClick=${list}>
      ${busy === 'list' ? html`<span class="spin"></span>` : ''} 更新清單</button>`;
  const effortField = html`<div class="field" style="width:170px"><span>思考深度（effort）</span>
    <${EffortSelect} levels=${data.efforts[way] || []} value=${(s.efforts || {})[p]} onChange=${(v) => upd('cloud', { efforts: { ...s.efforts, [p]: v } }).then(reload)} /></div>`;
  const sizeField = html`<div class="field" style="width:180px"><span>上傳的圖片長邊（px）</span>
    <select value=${s.image_px} onChange=${(e) => upd('cloud', { image_px: +e.target.value })}>
      <option value="768">768（最省）</option><option value="1024">1024（建議）</option><option value="1568">1568（最細緻）</option></select></div>`;
  const about = {
    'gemini/cli': html`<p class="small muted">${'PhotoSift 會在背景執行 Gemini CLI，把縮小後的照片放在暫存資料夾交給它，完成後刪除。'
      + '要留意三件事：Google 在 2026 年 6 月把免費帳號和 Google AI Pro／Ultra 訂閱移到 Antigravity CLI，Gemini CLI 現在只接受 Gemini Code Assist 授權或 API key；'
      + '它每次呼叫都會帶上工具自己的大量指令，同樣的照片比直接用 API 多花一兩萬 tokens；它也不能指定 effort 或強制輸出格式。'
      + '有 Google AI 訂閱請選左邊的「Google AI 訂閱」，沒有的話走 API key。'}</p>`,
    'gemini/agy': html`<p class="small muted">${'PhotoSift 會在背景執行你已經登入的 Antigravity CLI（agy 的非互動模式），把縮小後的照片放在暫存資料夾，請它用檢視檔案的工具打開，完成後刪除。'
      + '用量計入 Google AI Pro／Ultra 的訂閱額度；環境裡如果有 GEMINI_API_KEY 會先拿掉，否則 agy 會改扣那把 key 的錢。'
      + '它被限制在預設模式：改檔案和執行指令都需要有人同意，背景執行時等於一律拒絕。'}
      <b>${'這條路是對照工具內建的參數說明寫的，還沒有用真的訂閱帳號跑過。'}</b>${'請先按下面的「測試連線」：它會送一張紅色的小圖，確認模型真的看得到照片。'}</p>`,
  }[way] || html`<p class="small muted">PhotoSift 會在背景執行你已經登入的 ${T ? T.tool : ''}，把縮小後的照片放在暫存資料夾交給它，完成後刪除。不需要 API key，用量計入你的訂閱額度。這條路比 API 慢，每批照片大約要一到兩分鐘。
      ${p === 'claude' ? 'Anthropic 的文件說明訂閱登入是給訂閱者本人使用，開發產品應該用 API key；個人在自己電腦上這樣使用沒有被明文涵蓋，政策若有變動請以官方說明為準。' : ''}
      ${p === 'openai' ? 'Codex 自己預設的 effort 是 low，評照片建議選 medium。' : ''}</p>`;

  return html`<div class="card stack">
    <div><h2>外部模型 <span class="chip cloud">${!viaCli ? '需要 API key，會花 token' : way === 'gemini/cli' ? '透過命令列工具' : '使用訂閱，計入訂閱用量'}</span></h2>
      <div class="sub">只在需要判斷力的地方使用：比賽的評分標準、校準和決選，修圖複查，大師講評，展覽策展，以及模型研習。每次送出照片之前都會先讓你看過。</div></div>
    <div class="row wrap gap-s">${Object.entries(providers).map(([k, label]) => html`
      <span class="chip pick ${p === k ? 'on' : ''}" onClick=${() => upd('cloud', { provider: k })}>${label}${keys[k] || ((s.access || {})[k] || 'api') !== 'api' ? ' ✓' : ''}</span>`)}</div>

    ${ways.length > 1 && html`<div class="seg" style="max-width:${ways.length > 2 ? 640 : 520}px">${ways.map((a) => html`
      <button class=${access === a ? 'on' : ''} onClick=${() => upd('cloud', { access: { ...s.access, [p]: a } })}>${accessLabel(p, a)}${a === 'api' ? '' : '（實驗性）'}</button>`)}</div>`}

    ${viaCli ? html`
      <div class="note ${cli && cli.found && cli.logged_in !== false ? 'local' : 'bad'}">
        ${!cli ? html`<span class="spin"></span> 檢查 ${T.cmd} 指令…`
          : !cli.found ? html`找不到 <code>${T.cmd}</code> 指令。請先安裝 ${T.tool}${T.install ? `（${T.install}）` : ''}，然後${T.login}。裝在不常見的位置時，可以在下方填入完整路徑。`
          : cli.logged_in === false ? html`找到了 <span class="mono">${cli.found}</span>，但還沒登入。請${T.login}。`
          : html`找到 <span class="mono">${cli.found}</span>　${cli.detail}`}
        　<a onClick=${checkCli}>重新檢查</a></div>
      <div class="row wrap top">${modelField}${effortField}${sizeField}</div>
      <div class="row wrap top">
        <div class="field" style="width:420px"><span>${T.cmd} 的完整路徑（找不到時才需要填）</span>
          <input type="text" class="mono" value=${(s.cli_paths || {})[tool] || ''} placeholder="自動尋找"
            onChange=${(e) => upd('cloud', { cli_paths: { ...s.cli_paths, [tool]: e.target.value.trim() } }).then(refresh)} /></div></div>
      ${about}
    ` : html`
      <div class="row wrap top">${modelField}${effortField}${sizeField}</div>
      <div class="row wrap top">
        <div class="field" style="width:420px"><span>${providers[p]} API key　${src ? html`<span class="chip local">已設定，${srcText[src]}</span>` : html`<span class="chip bad">尚未設定</span>`}</span>
          <input type="password" autocomplete="off" value=${key} onInput=${(e) => setKey(e.target.value)} placeholder=${src ? '輸入新的 key 可以取代目前的' : '貼上 API key'} /></div>
        <button class="btn primary" style="margin-top:23px" disabled=${!key.trim()} onClick=${() => saveKey(key)}>儲存</button>
        ${src && src !== 'env' && html`<button class="btn danger" style="margin-top:23px" onClick=${() => saveKey('')}>移除</button>`}
      </div>
      <p class="small muted">API key 會存進系統鑰匙圈（系統沒有鑰匙圈時，存成只有你能讀取的本機檔案），不會寫進程式的資料夾。${p === 'claude' ? '已經用 ant auth login 登入的話，可以不用填。' : ''}</p>
    `}
    ${sug.model && html`<p class="small muted">模型選單是 ${data.suggested.as_of} 整理的備選，按「更新清單」可以把供應商現在列出的也加進來。評價照片的建議起點是 <code>${sug.model}</code>、effort ${sug.effort}；照片量大、想省 token 時用 <code>${sug.saver}</code>。
      實際哪個適合你的照片，把它們放進下面的評審團比一場就知道。</p>`}
    <div class="row"><button class="btn" disabled=${!!busy} onClick=${test}>${busy === 'test' ? html`<span class="spin"></span>` : html`<${Icon} name="cloud" size=${14} />`} 測試連線</button>
      <span class="small muted">送出一張紅色的小測試圖，確認${viaCli ? '命令列工具' : '金鑰和模型'}可以正常使用，而且模型真的看得到圖片。${busy === 'test' && viaCli ? '命令列工具啟動比較慢，請稍候。' : ''}</span></div>
  </div>`;
}

const LETTERS = '甲乙丙丁';

function PanelCard({ s, data, upd, reload }) {
  const panel = s.panel || [];
  const [busy, setBusy] = useState(-1);
  const set = (next) => upd('cloud', { panel: next }).then(reload);
  const fresh = (prov, access = 'api') => {
    const g = data.suggested[prov] || {};
    const levels = data.efforts[`${prov}/${access}`] || [];
    // the suggested model is an API name; a command-line tool starts from its own default
    return { provider: prov, access, model: access === 'api' ? g.model || '' : '', effort: levels.includes(g.effort) ? g.effort : '' };
  };
  const patch = (i, change) => set(panel.map((t, k) => (k === i ? { ...t, ...change } : t)));
  const add = () => {
    if (!panel.length) { const { name, ...cur } = data.panel[0]; return set([cur]); } // start from the provider in use
    const used = new Set(panel.map((t) => t.provider));
    set([...panel, fresh(Object.keys(data.providers).find((k) => !used.has(k)) || s.provider)]);
  };
  const test = async (i) => {
    setBusy(i);
    try { testToast(await api('/cloud/test', { method: 'POST', body: { spec: panel[i] } }), `評審${LETTERS[i]} `); } catch (e) { fail(e); }
    setBusy(-1);
  };
  return html`<div class="card stack">
    <div><h2>研習的評審團</h2>
      <div class="sub">「大師 → 模型研習」裡和地端模型一起評照片的外部模型，最多 ${data.max_panel} 位。可以放不同家的模型，也可以放同一個模型的不同 effort：研習結束會並排列出每一位的給分習慣、彼此的一致度、用掉的 token 和時間。排第一的負責寫給地端模型的建議。</div></div>
    ${panel.length === 0
      ? html`<p class="muted">還沒有設定，研習時只會用上面選的外部模型：${data.panel[0].name}。</p>`
      : html`<div class="stack gap-s">${panel.map((t, i) => html`<div class="panel-row" key=${i}>
          <b>評審${LETTERS[i]}</b>
          <select value=${t.provider} onChange=${(e) => patch(i, fresh(e.target.value))}>
            ${Object.entries(data.providers).map(([k, label]) => html`<option value=${k}>${label}</option>`)}</select>
          <select value=${t.access} onChange=${(e) => patch(i, fresh(t.provider, e.target.value))}>
            ${(data.access[t.provider] || ['api']).map((a) => html`<option value=${a}>${a === 'api' ? 'API key' : CLI[toolKey(t.provider, a)].tool}</option>`)}</select>
          <${ModelPicker} options=${data.models[`${t.provider}/${t.access}`]} value=${t.model || ''} allowDefault=${t.access !== 'api'} retired=${data.retired}
            onChange=${(v) => patch(i, { model: v })} />
          <${EffortSelect} levels=${data.efforts[`${t.provider}/${t.access}`] || []} value=${t.effort} onChange=${(v) => patch(i, { effort: v })} />
          <button class="btn sm" disabled=${busy >= 0} onClick=${() => test(i)}>${busy === i ? html`<span class="spin"></span>` : '測試'}</button>
          <button class="btn ghost sm danger" title="移除" onClick=${() => set(panel.filter((_, k) => k !== i))}><${Icon} name="trash" size=${14} /></button>
        </div>`)}</div>`}
    <div class="row wrap"><button class="btn" disabled=${panel.length >= data.max_panel} onClick=${add}>加入評審</button>
      <span class="small muted">API 的金鑰用上面各家已儲存的那一把；命令列工具用它自己的登入。某一位連不上時，研習會跳過它繼續進行。</span></div>
  </div>`;
}

function AnalysisForm({ a, disabled, onApply }) {
  const [f, setF] = useState(a);
  useEffect(() => setF(a), [a]);
  const num = (k, label, hint, step, min, max) => html`<div class="field" style="width:200px"><span>${label}</span>
    <input type="number" step=${step} min=${min} max=${max} value=${f[k]} onInput=${(e) => setF({ ...f, [k]: +e.target.value })} />
    <span class="faint">${hint}</span></div>`;
  const dirty = JSON.stringify(f) !== JSON.stringify(a);
  return html`<div class="stack">
    <div class="row wrap top">
      ${num('event_gap_hours', '事件間隔（小時）', '超過這麼久沒拍照就算新的事件', 0.5, 0.5, 72)}
      ${num('burst_window_s', '連拍時間範圍（秒）', '這段時間內相似的照片歸成一組', 10, 5, 3600)}
      ${num('burst_sim', '連拍相似度門檻', '0.8～0.98，越高越嚴格', 0.01, 0.8, 0.99)}
      ${num('blur_below', '模糊判定門檻', '清晰度低於這個數值視為模糊', 1, 0, 100)}
    </div>
    <div><button class="btn" disabled=${disabled || !dirty} onClick=${() => onApply(f)}>套用</button></div>
  </div>`;
}
