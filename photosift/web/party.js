// A gathering, shared with the friends who were there: who came, the best of each part of the evening,
// gentle edits, a message for the group chat, and a folder sized for a chat app.
import { html, useState, useEffect, useCallback, api, fail, toast, useApp, Icon, Dialog, usePickFolder, thumb, n0 } from './ui.js';
import { PhotoViewer } from './library.js';

const mb = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(2)} GB` : `${(n / 1e6).toFixed(1)} MB`);
const when = (ts) => new Date(ts * 1000).toLocaleString('zh-TW', { hour12: false }).slice(0, -3);
const day = (ts) => (ts ? new Date(ts * 1000).toLocaleDateString('zh-TW') : '');
const KIND = { group: '合照', people: '人物', candid: '抓拍', food: '食物', venue: '場地', detail: '細節', other: '其他' };
const SIZE_NOTE = { 0: '原尺寸，自己留存或當作品', 1600: '最省空間，手機看剛好', 2048: '手機和筆電都清楚，建議', 2560: '大螢幕全螢幕看也清楚', 3072: '要留著印小張照片' };

function Create({ onClose, onSaved }) {
  const [events, setEvents] = useState(null);
  const [sel, setSel] = useState([]);
  const [name, setName] = useState('');
  const [count, setCount] = useState(40);
  const [kind, setKind] = useState('party');
  const [others, setOthers] = useState(3);
  const [busy, setBusy] = useState(false);
  useEffect(() => { api('/events').then(setEvents).catch(fail); }, []);
  const toggle = (e) => {
    const on = sel.includes(e.id);
    setSel(on ? sel.filter((v) => v !== e.id) : [...sel, e.id]);
    if (!on && !name.trim()) setName(e.title || '');
  };
  const save = async () => {
    setBusy(true);
    const spec = kind === 'sport' ? { kind, others } : { count };
    try { onSaved(await api('/parties', { body: { name, events: sel, spec } })); } catch (e) { fail(e); setBusy(false); }
  };
  const photos = (events || []).filter((e) => sel.includes(e.id)).reduce((a, e) => a + (e.count || 0), 0);
  return html`<${Dialog} wide title="新增聚會照片集" sub="選這場聚會的照片在哪個活動裡。活動是相片庫依拍攝時間和地點自動切出來的；一場聚會被切成兩段的話，兩個都勾。" onClose=${onClose}
    footer=${html`<span class="small muted grow">${sel.length ? `${sel.length} 個活動、${n0(photos)} 張照片` : '還沒有選活動'}</span>
      <button class="btn" onClick=${onClose}>取消</button>
      <button class="btn primary" disabled=${busy || !sel.length} onClick=${save}>建立</button>`}>
    <div class="row wrap top gap-l" style="margin-bottom:12px">
      <div class="field"><span>類型</span><div class="seg">
        <button class=${kind === 'party' ? 'on' : ''} onClick=${() => setKind('party')}>聚會</button>
        <button class=${kind === 'sport' ? 'on' : ''} onClick=${() => setKind('sport')}>運動比賽</button></div></div>
      <div class="field grow"><span>名稱</span><input type="text" value=${name} placeholder=${kind === 'sport' ? '校慶大隊接力' : '阿明的生日聚會'} onInput=${(e) => setName(e.target.value)} /></div>
      ${kind === 'party' ? html`<div class="field" style="width:140px"><span>要分享幾張</span><input type="number" min="1" value=${count} onChange=${(e) => setCount(+e.target.value)} /></div>`
        : html`<div class="field" style="width:170px"><span>其他場各留幾串</span><input type="number" min="0" max="20" value=${others} onChange=${(e) => setOthers(+e.target.value)} /></div>`}
    </div>
    ${kind === 'sport' && html`<p class="small muted">運動比賽：高速連拍會依拍攝時間切成一串一串，每串挑一張；主角（例如弟弟）有出現的每一串都留，其他場只留最好的幾串。輸出原尺寸、保留相機資訊，只移除 GPS。</p>`}
    ${!events && html`<div class="row muted"><span class="spin"></span> 讀取中…</div>`}
    ${events && !events.length && html`<p class="muted">相片庫還沒有活動。先到「圖庫」加入資料夾並分析。</p>`}
    <div class="outings">${(events || []).slice(0, 60).map((e) => html`<div key=${e.id} class="outing ${sel.includes(e.id) ? 'picked' : ''}" onClick=${() => toggle(e)}>
      ${e.cover_id ? html`<img loading="lazy" src=${thumb(e.cover_id)} alt="" />` : html`<div class="noimg"></div>`}
      <div class="stack gap-s grow"><b class="ellipsis">${sel.includes(e.id) ? '✓ ' : ''}${e.title}</b>
        <span class="small muted">${day(e.start_ts)}${e.place ? `・${e.place}` : ''}</span><span class="small">${e.count} 張</span></div></div>`)}</div>
  <//>`;
}

export function Parties({ id }) {
  const { go, jobTick, status } = useApp();
  const [list, setList] = useState(null);
  const [creating, setCreating] = useState(false);
  const load = useCallback(() => api('/parties').then(setList).catch(fail), []);
  useEffect(() => { load(); }, [jobTick, id]);
  if (id) return html`<div class="page"><${Party} key=${id} id=${id} onDeleted=${() => { load(); go('party'); }} /></div>`;
  return html`<div class="page">
    <div class="page-head"><div class="grow"><h1>聚會分享</h1>
      <span class="sub">聚會的照片要問的不是拍得好不好，而是照片裡的人想不想收到：眼睛張開、表情自然、每段時間都有、每個來的人都有幾張好的。
        地端模型看照片、在這台電腦上認人臉；外部模型只會收到文字，用來寫群組訊息。運動比賽的高速連拍也在這裡：選「運動比賽」，每串挑一張、主角優先。</span></div>
      <button class="btn primary" onClick=${() => setCreating(true)}>新增聚會照片集</button></div>
    ${status && !status.analysed && html`<div class="empty"><p>先到「圖庫」加入資料夾並分析。</p></div>`}
    ${list && !list.length && html`<div class="empty"><p>還沒有聚會照片集。按「新增聚會照片集」，選這場聚會所在的活動。</p></div>`}
    <div class="outings">${(list || []).map((x) => html`<div class="outing" key=${x.id} onClick=${() => go('party', x.id)}>
      ${x.cover_id ? html`<img loading="lazy" src=${thumb(x.cover_id)} alt="" />` : html`<div class="noimg"></div>`}
      <div class="stack gap-s grow"><b class="ellipsis">${x.kind === 'sport' ? html`<span class="chip local">運動</span> ` : ''}${x.name}</b><span class="small muted">${x.photos} 張候選</span>
        ${x.kind === 'sport' ? html`<span class="small">選了 ${x.chosen} 張</span>`
          : html`<span class="small ${x.chosen === x.count ? '' : 'faint'}">選了 ${x.chosen} / ${x.count} 張</span>`}</div></div>`)}</div>
    ${creating && html`<${Create} onClose=${() => setCreating(false)} onSaved=${(x) => { setCreating(false); go('party', x.id); }} />`}
  </div>`;
}

function Step({ ix, kind, done, title, hint, action, children }) {
  return html`<section class="step ${kind || ''} ${done ? 'done' : ''}">
    <header><span class="ix">${done ? html`<${Icon} name="check" size=${14} />` : ix}</span>
      <div class="grow"><h2>${title}　${kind && html`<span class="chip ${kind}">${kind === 'cloud' ? '外部模型・只送文字' : '地端模型'}</span>`}</h2>
        <div class="sub">${hint}</div></div>${action}</header>
    ${children && html`<div class="content">${children}</div>`}
  </section>`;
}

// Someone's faces, to take out the ones that are not them.
function Person({ pe, base, onClose, onChanged }) {
  const [faces, setFaces] = useState(pe.face_ids);
  const notThem = async (f) => {
    try { await api(`/faces/${f}/not`, { method: 'POST' }); setFaces(faces.filter((v) => v !== f)); onChanged(); } catch (e) { fail(e); }
  };
  return html`<${Dialog} title=${pe.name || '還沒有名字'} sub="這些臉被認為是同一個人。點「不是」把認錯的拿掉，之後不會再被放回這個人。" onClose=${onClose}
    footer=${html`<button class="btn primary" onClick=${onClose}>完成</button>`}>
    <div class="facegrid">${faces.map((f) => html`<div key=${f} class="face"><img src=${`/api/faces/${f}.jpg`} alt="" />
      <button class="btn small" onClick=${() => notThem(f)}>不是</button></div>`)}</div>
    ${pe.photos > faces.length && html`<p class="small muted">只列出前 ${faces.length} 張臉。</p>`}
  <//>`;
}

function People({ x, base, reload }) {
  const [names, setNames] = useState({});
  const [open, setOpen] = useState(null);
  const put = async (pe, body) => {
    try { await api('/people/' + pe.id, { method: 'PUT', body }); reload(); } catch (e) { fail(e); }
  };
  const save = (pe) => {
    const v = (names[pe.id] ?? pe.name).trim();
    if (v !== pe.name) put(pe, { name: v });
  };
  const shown = x.people.filter((p) => !p.hidden);
  const hidden = x.people.filter((p) => p.hidden);
  const per = x.spec.per_person;
  return html`
    ${!x.people.length && html`<p class="muted small">${x.faces.scanned < x.faces.total ? '還沒找人臉。按上面的「開始整理」。' : '沒有找到出現兩次以上的人。'}</p>`}
    <div class="people">${shown.map((pe) => html`<div class="person" key=${pe.id}>
      <img src=${`/api/faces/${pe.cover_face}.jpg`} alt="" onClick=${() => setOpen(pe)} title="看這個人的所有臉" />
      <input type="text" placeholder="輸入名字" value=${names[pe.id] ?? pe.name} onInput=${(e) => setNames({ ...names, [pe.id]: e.target.value })}
        onBlur=${() => save(pe)} onKeyDown=${(e) => e.key === 'Enter' && e.target.blur()} />
      <span class="small ${pe.shared_good >= Math.min(per, pe.good) ? 'muted' : 'bad'}">在 ${pe.photos} 張裡・分享 ${pe.shared} 張${pe.good ? `（好的 ${pe.shared_good}）` : ''}</span>
      <a class="small faint" onClick=${() => put(pe, { hidden: true })}>不是來賓</a></div>`)}</div>
    <p class="small muted">取一樣的名字，兩組會合併成同一個人。「不是來賓」用在路人、海報或照片裡的照片；他們不會被要求入鏡。
      ${x.faces.small + x.faces.single > 0 && ` 另有 ${x.faces.small} 張臉太小認不出是誰、${x.faces.single} 張臉只出現一次，這些不列出來。`}</p>
    ${hidden.length > 0 && html`<div class="row wrap small muted">已排除：${hidden.map((pe) => html`<a key=${pe.id} onClick=${() => put(pe, { hidden: false })}>${pe.name || `#${pe.id}`} 還原</a>`)}</div>`}
    ${open && html`<${Person} pe=${open} base=${base} onClose=${() => setOpen(null)} onChanged=${reload} />`}`;
}

function Tile({ p, mixed, onToggle, onOpen }) {
  const lk = p.look || {};
  const state = p.mine === 'keep' ? 'keep' : p.mine === 'drop' ? 'drop' : p.shared ? 'on' : '';
  const blurWhy = p.blur === 'blurry' ? (lk.focus === 'blurry' ? '地端模型看放大的局部判斷是糊的' : '臉的細節明顯比這場其他照片少，量起來是糊的')
    : p.blur === 'soft' ? '略軟：手機上看不太出來，但分數會打折' : '';
  const tip = [p.time, lk.caption, blurWhy, mixed && !p.read && '還沒用聚會的標準評過，程式不會自動選它', p.why && `選它：${p.why}`, lk.flaws && lk.flaws.length && `問題：${lk.flaws.join('、')}`,
    p.people.length && `有：${p.people.map((q) => q.name || '未命名').join('、')}`].filter(Boolean).join('\n');
  return html`<div class="ptile ${state}" title=${tip}>
    <img loading="lazy" src=${thumb(p.photo_id)} alt="" onClick=${onToggle} />
    <span class="score">${Math.round(p.score)}</span>
    ${p.mine && html`<span class="mine">${p.mine === 'keep' ? '你留的' : '你拿掉的'}</span>`}
    <span class="tags">${mixed && !p.read && html`<span class="chip">未評</span>`}
      ${p.blur === 'blurry' && html`<span class="chip bad">模糊</span>`}${p.blur === 'soft' && html`<span class="chip">略軟</span>`}
      ${lk.eyes_closed && html`<span class="chip bad">閉眼</span>`}
      ${lk.kind === 'group' && html`<span class="chip local">合照</span>`}</span>
    <a class="zoom" onClick=${onOpen} title="看大圖"><${Icon} name="search" size=${13} /></a>
  </div>`;
}

function Words({ x, call, busy, during, cloud, local }) {
  const w = x.words;
  const [preview, setPreview] = useState(null);
  const write = (use_cloud) => during(use_cloud ? 'words' : 'words-local', async () => {
    if (w && w.message && !window.confirm('會重寫群組訊息和每段的說明，包含你改過的。確定嗎？')) return;
    const r = await call('/words', { use_cloud });
    if (r) toast('文案寫好了' + (r.words.tokens ? `，用了 ${n0(r.words.tokens)} tokens（只送文字）` : '') + '。');
  });
  const edit = (body) => call('/words', body, 'PUT');
  const copy = () => navigator.clipboard.writeText(x.words_plain).then(() => toast('已複製，可以直接貼到 LINE。')).catch(() => toast('無法複製，請手動選取文字。', 'err'));
  const sp = x.spec;
  return html`
    <div class="row wrap top gap-l">
      <div class="field" style="width:120px"><span>語氣</span><select value=${sp.tone} onChange=${(e) => call('', { spec: { tone: e.target.value } }, 'PUT')}>
        ${x.tones.map((t) => html`<option value=${t}>${t}</option>`)}</select></div>
      <div class="field grow"><span>想帶到的話（要謝誰、發生了什麼、下次的約定）</span><input type="text" value=${sp.notes} placeholder="謝謝小美訂位、阿明請的蛋糕"
        onChange=${(e) => call('', { spec: { notes: e.target.value } }, 'PUT')} /></div>
    </div>
    <label class="check small"><input type="checkbox" checked=${sp.names} onChange=${(e) => call('', { spec: { names: e.target.checked } }, 'PUT')} />
      文案可以提到人名（用你替人臉取的名字）。不勾的話，模型不會看到任何名字。</label>
    <div class="row wrap">
      <button class="btn cloud" disabled=${!!busy || !cloud.has_key || !x.shared} onClick=${() => write(true)}>${busy === 'words' ? html`<span class="spin"></span>` : ''} 用外部模型寫</button>
      <button class="btn local" disabled=${!!busy || !local.ok || !x.shared} onClick=${() => write(false)}>${busy === 'words-local' ? html`<span class="spin"></span>` : ''} 用地端模型寫</button>
      <a class="small" onClick=${() => api(`/parties/${x.id}/words/text`).then((r) => setPreview(r.text)).catch(fail)}>看會送出去的文字</a>
      <span class="grow"></span>
      ${w && w.message && html`<button class="btn" onClick=${copy}>複製全部</button>`}
    </div>
    ${w && html`<div class="stack gap-s">
      <div class="field"><span>群組訊息</span><textarea rows="4" value=${w.message} onChange=${(e) => edit({ message: e.target.value })}></textarea></div>
      ${(w.parts || []).map((d, k) => html`<div class="row" key=${k}><span class="chip" style="min-width:90px">${d.title}</span>
        <input type="text" class="grow" value=${d.line} onChange=${(e) => edit({ parts: w.parts.map((q, j) => (j === k ? { ...q, line: e.target.value } : q)) })} /></div>`)}
      <div class="field"><span>結尾</span><input type="text" value=${w.thanks} onChange=${(e) => edit({ thanks: e.target.value })} /></div>
      ${w.model && html`<span class="small faint">${w.cloud ? '外部' : '地端'}模型 ${w.model} 寫的，${when(w.at)}。輸出時會存成「分享文案.txt」。</span>`}
    </div>`}
    ${preview && html`<${Dialog} title="會送給模型的文字" sub="只有這些文字，沒有任何照片。" onClose=${() => setPreview(null)}
      footer=${html`<button class="btn primary" onClick=${() => setPreview(null)}>關閉</button>`}><pre class="sent">${preview}</pre><//>`}`;
}

function Party({ id, onDeleted }) {
  const { status, startJob, jobTick, go } = useApp();
  const [x, setX] = useState(null);
  const [busy, setBusy] = useState('');
  const [view, setView] = useState(null);
  const [zip, setZip] = useState(false);
  const [est, setEst] = useState(null);
  const [coverAt, setCoverAt] = useState(0);
  const [noFaces, setNoFaces] = useState(false);
  const [pickFolder, folderDlg] = usePickFolder();
  const base = '/parties/' + id;
  const load = useCallback(() => api(base).then(setX).catch(fail), [id]);
  useEffect(() => { load(); }, [id, jobTick]);
  useEffect(() => { if (x && x.shared) api(base + '/estimate').then(setEst).catch(() => setEst(null)); }, [x && x.shared, x && x.spec.px, x && x.spec.quality, x && x.spec.cap_mb]);
  if (!x) return html`<div></div>`;
  if (x.kind === 'sport') return html`<${Race} x=${x} setX=${setX} load=${load} base=${base} onDeleted=${onDeleted} />`;
  const cloud = status ? status.cloud : {};
  const local = status ? status.local : {};
  const sp = x.spec;
  const call = (path, body, method) => api(base + path, { method: method || 'POST', body: body || {} }).then((r) => { setX(r); return r; }).catch(fail);
  const during = async (key, fn) => { setBusy(key); try { await fn(); } finally { setBusy(''); } };
  const toggle = (p) => call(`/photos/${p.photo_id}`, { mine: p.shared ? (p.mine === 'keep' ? null : 'drop') : (p.mine === 'drop' ? null : 'keep') }, 'PATCH');
  const ids = x.photos.map((p) => p.photo_id);
  const open = (pid) => setView({ ids, index: ids.indexOf(pid) });
  const rename = (k, title) => title.trim() && call(`/parts/${k}`, { title }, 'PUT');
  const prepared = x.faces.scanned === x.faces.total && x.looked === x.photos.length;
  const pending = x.retouch.pending.length;
  const decide = (action) => call('/retouch/decide', { action }).then((r) => r && toast(action === 'accept' ? `套用了 ${r.done} 張的後製。原始檔沒有變動。` + (r.skipped ? `${r.skipped} 張你已經自己修過，保留你的版本。` : '') : '已略過這些提案。'));
  const pack = async () => {
    const dest = await pickFolder('分享照片要放在哪裡？', '放在這裡');
    if (dest) startJob(base + '/package', { dest, zip });
  };
  const remove = async () => {
    if (!window.confirm(`刪除「${x.name}」？照片、人臉的名字和已經輸出的資料夾都不受影響。`)) return;
    try { await api(base, { method: 'DELETE' }); onDeleted(); } catch (e) { fail(e); }
  };
  const lo = x.left_out || {};
  const outs = [lo.rejected && `你剔除的 ${lo.rejected} 張`, lo.documents && `文件 ${lo.documents} 張`, lo.unreadable && `讀不到的 ${lo.unreadable} 張`].filter(Boolean);
  const leftOut = `（活動裡共 ${lo.total ?? x.photos.length} 張${outs.length ? `，不算${outs.join('、')}` : '，全部都在'}。連拍和模糊的照片也留著，由評估決定）`;
  const unread = x.looked ? x.photos.filter((p) => !p.read && p.mine !== 'keep').length : 0;
  const held = x.photos.filter((p) => (p.blur === 'blurry' || (p.look && p.look.eyes_closed)) && p.mine !== 'keep').length;
  const short = x.people.filter((pe) => !pe.hidden && pe.photos >= 2 && pe.shared_good < Math.min(sp.per_person, pe.good));
  return html`
    <div class="page-head"><div class="grow"><a class="small" onClick=${() => go('party')}>← 所有聚會</a>
      <h1>${x.name}</h1><span class="sub">${x.events.map((e) => `${e.title}（${day(e.start_ts)}）`).join('、')}・${x.photos.length} 張候選${leftOut}</span></div>
      <a class="small faint" onClick=${remove}>刪除</a></div>

    <${Step} ix="1" kind="local" done=${prepared && x.shared > 0} title="整理" hint=${html`在這台電腦上找出照片裡的人並分組、地端模型逐張看「照片裡的人會不會想收到這張」、依拍攝時間把聚會切成幾段並命名，然後先選一次。
      ${local.ok ? `地端模型 ${local.model} 每張大約幾秒到十幾秒。` : '地端模型沒有連上：會跳過逐張評語，只用照片本身的品質選。'}照片不會離開這台電腦。`}
      action=${html`<div class="stack gap-s" style="align-items:flex-end">
        <button class="btn local" onClick=${() => startJob(base + '/prepare', { faces: !noFaces, look: true })}>${prepared ? '補做新的照片' : '開始整理'}</button>
        <label class="check small"><input type="checkbox" checked=${noFaces} onChange=${(e) => setNoFaces(e.target.checked)} /> 不做人臉辨識</label></div>`}>
      <div class="row wrap small muted">
        <span>人臉：${x.faces.scanned} / ${x.faces.total} 張已找${x.faces.ready ? '' : '（第一次會下載約 39 MB 的人臉模型）'}</span>
        <span>地端評語：${x.looked} / ${x.photos.length} 張</span><span>分成 ${x.segments.length} 段</span></div>
    <//>

    <${Step} ix="2" done=${x.people.some((p) => p.name)} title="誰來了" hint=${`替每組臉取名字。程式會讓每個來的人（出現兩次以上）至少有 ${sp.per_person} 張好照片：眼睛張開、臉夠清楚。紅字是還不夠的人。名字只存在這台電腦。`}>
      <${People} x=${x} base=${base} reload=${load} />
    <//>

    <${Step} ix="3" done=${x.shared >= sp.count} title=${`選照片：${x.shared} / ${sp.count} 張`} hint="程式只從評過、清楚、沒有人閉眼的照片裡選。點照片切換要不要分享；你點過的會一直照你的意思，重新選也不會改。滑鼠停在照片上看地端模型的說法和選它的理由。"
      action=${html`<div class="row"><div class="field" style="width:90px"><span>張數</span><input type="number" min="1" value=${sp.count} onChange=${(e) => call('', { spec: { count: +e.target.value } }, 'PUT')} /></div>
        <button class="btn local" onClick=${() => startJob(base + '/prepare', { faces: !noFaces, look: true })}
          title="先評估還沒評過的照片（已經評過的不重做），再重新選">評估後重新選</button></div>`}>
      ${unread > 0 && html`<p class="small">${unread} 張還沒用聚會的標準評過${x.looked ? '' : '（評過的會先看放大的局部判斷清不清楚、有沒有閉眼）'}，程式不會自動選它們。按「評估後重新選」${local.ok ? '' : '（地端模型目前沒有連上）'}。</p>`}
      ${held > 0 && html`<p class="small muted">${held} 張因為模糊或有人閉眼，程式不會選（照片上標著「模糊」「閉眼」）；你點選留下的不受影響。</p>`}
      ${short.length > 0 && html`<p class="small bad">${short.map((pe) => pe.name || '未命名').join('、')} 的好照片還不夠，按「評估後重新選」會補上，或自己在下面點選。</p>`}
      ${x.segments.map((s, k) => {
        const ps = x.photos.filter((p) => p.part === k);
        return html`<div class="part" key=${k}>
          <div class="row"><input type="text" class="title" value=${s.title} onChange=${(e) => rename(k, e.target.value)} />
            <span class="small muted">${s.n} 張，分享 ${ps.filter((p) => p.shared).length} 張${s.by === 'model' ? '・標題是地端模型取的' : ''}</span></div>
          <div class="ptiles">${ps.map((p) => html`<${Tile} key=${p.photo_id} p=${p} mixed=${x.looked > 0} onToggle=${() => toggle(p)} onOpen=${() => open(p.photo_id)} />`)}</div></div>`;
      })}
    <//>

    <${Step} ix="4" kind="local" done=${x.shared > 0 && !pending && x.retouch.none === 0} title="後製" hint=${html`地端模型替要分享的照片提出溫和的修正：提亮暗的室內、膚色自然、轉正，不做風格化的調色，也不裁掉任何人。
      提案不會自動套用。要一張張看可以到「大師 → 批次後製」。`}
      action=${html`<button class="btn local" disabled=${!local.ok || !x.shared} onClick=${() => startJob(base + '/retouch')}>提出後製</button>`}>
      <div class="row wrap small">
        <span>${x.retouch.edited} 張已有後製</span><span>${pending} 張提案等你決定</span><span class="muted">${x.retouch.none} 張還沒提案或不需要修</span>
        <span class="grow"></span>
        ${pending > 0 && html`<button class="btn" onClick=${() => decide('reject')}>全部略過</button><button class="btn primary" onClick=${() => decide('accept')}>全部套用</button>`}
      </div>
    <//>

    <${Step} ix="5" kind="cloud" done=${!!(x.words && x.words.message)} title="群組訊息" hint="一段貼到群組的開場、每一段時間一句話、一句結尾。外部模型只會收到聚會名稱、日期地點、每段的時間和地端模型寫的畫面描述，以及你寫的話；不會收到任何照片。">
      <${Words} x=${x} call=${call} busy=${busy} during=${during} cloud=${cloud} local=${local} />
    <//>

    <${Step} ix="6" done=${x.packages.length > 0} title="輸出" hint="照片縮成好傳的大小、轉成 sRGB，GPS 位置一律移除。資料夾裡有照片（依時間排序、檔名帶段落）、一張封面拼圖和分享文案。"
      action=${html`<button class="btn primary" disabled=${!x.shared} onClick=${pack}>輸出資料夾</button>`}>
      <div class="row wrap top gap-l">
        <div class="field" style="width:230px"><span>長邊</span><select value=${sp.px} onChange=${(e) => call('', { spec: { px: +e.target.value } }, 'PUT')}>
          ${x.sizes.map((v) => html`<option value=${v}>${v} px・${SIZE_NOTE[v]}</option>`)}</select></div>
        <div class="field" style="width:100px"><span>JPEG 品質</span><input type="number" min="60" max="95" value=${sp.quality} onChange=${(e) => call('', { spec: { quality: +e.target.value } }, 'PUT')} /></div>
        <div class="field" style="width:150px"><span>總大小上限（MB，0 不限）</span><input type="number" min="0" step="10" value=${sp.cap_mb} onChange=${(e) => call('', { spec: { cap_mb: +e.target.value } }, 'PUT')} /></div>
        <div class="field" style="width:190px"><span>拍攝資訊</span><select value=${sp.exif} onChange=${(e) => call('', { spec: { exif: e.target.value } }, 'PUT')}>
          <option value="time">只留拍攝時間</option><option value="none">全部移除</option></select></div>
        <label class="check small" style="align-self:flex-end"><input type="checkbox" checked=${zip} onChange=${(e) => setZip(e.target.checked)} /> 另外壓成 zip</label>
      </div>
      <span class="small muted">${est && est.bytes ? `預估 ${x.shared} 張約 ${mb(est.bytes)}（每張約 ${(est.each / 1e6).toFixed(1)} MB）。` : ''}
        留著拍攝時間，朋友存到手機後照片會排在正確的日期。LINE 相簿每本最多 1,000 張、一次最多上傳 300 張，每個月另有上傳上限；用一般或高畫質上傳時 LINE 還會再壓縮一次。</span>
      <div class="row"><a class="small" onClick=${() => setCoverAt(Date.now())}>預覽封面拼圖</a></div>
      ${coverAt > 0 && html`<img class="coverprev" src=${`/api${base}/cover?t=${coverAt}`} alt="封面拼圖" onClick=${() => setCoverAt(0)} />`}
      ${x.packages.length > 0 && html`<div>${[...x.packages].reverse().map((p) => html`<div class="row small pkgrow" key=${p.at}>
        <span class="chip local">分享</span><span>${p.count} 張・${mb(p.bytes)}・長邊 ${p.px} px</span><span class="muted">${when(p.at)}</span>
        <span class="grow mono ellipsis ${p.exists ? '' : 'faint'}" title=${p.folder}>${p.folder}${p.exists ? '' : '（已移走或刪除）'}</span>
        ${p.exists && html`<a onClick=${() => api(base + '/reveal', { body: { at: p.at } }).catch(fail)}>打開資料夾</a>`}</div>`)}</div>`}
    <//>
    ${view && html`<${PhotoViewer} ids=${view.ids} index=${view.index} onClose=${() => { setView(null); load(); }} />`}
    ${folderDlg}`;
}

// ---------------------------------------------------------------- race day
// A thousand burst frames: one frame from every burst the subject is in, and the best few of each race.

const SPORT_EXIF = { camera: '保留相機資訊，只移除 GPS', time: '只留拍攝時間', none: '全部移除' };

// One burst: every frame in the order it was shot, the one kept, and clicking on the subject to show who they are.
function Burst({ x, b, call, onClose, onRef }) {
  const by = Object.fromEntries(x.photos.map((p) => [p.photo_id, p]));
  const [at, setAt] = useState(b.shown);
  const [marking, setMarking] = useState(false);
  const p = by[at];
  const lk = p.look || {};
  const act = async (action) => {  // a burst given up or given back: the race's other bursts are chosen again at once
    const r = await call('/bursts', { photo_id: at, action });
    if (r && action !== 'pick') { await call('/choose'); onClose(); }
  };
  const mark = (e) => {
    if (!marking) return;
    const r = e.currentTarget.getBoundingClientRect();
    onRef({ photo_id: at, x: (e.clientX - r.left) / r.width, y: (e.clientY - r.top) / r.height });
    setMarking(false);
  };
  const refs = (x.sport.refs || []).filter((r) => r.photo_id === at);
  const note = [p.time, lk.caption, p.blur === 'blurry' ? '糊掉：跑者本身不清楚' : p.blur === 'soft' ? '略軟' : '', lk.eyes_closed && '閉眼', lk.flaws && lk.flaws.length && `問題：${lk.flaws.join('、')}`,
    p.why && `選它：${p.why}`, p.file].filter(Boolean).join('・');
  return html`<${Dialog} wide title=${`第 ${b.k + 1} 串・${b.n} 張${b.subject ? '・有主角' : ''}`} sub="依拍攝順序排列。點下面的小圖切換，「用這張」換成你要的那一張；程式只會從地端模型看過的幾張裡挑。" onClose=${onClose}
    footer=${html`<a class="small" onClick=${() => act('reset')}>回到程式選的</a><span class="grow"></span>
      <button class="btn" onClick=${() => act('none')}>這串都不要</button>
      <button class="btn primary" onClick=${() => act('pick')}>${p.mine === 'keep' ? '✓ 用這張' : '用這張'}</button>`}>
    <div class="burstwrap"><div class="burstbig ${marking ? 'marking' : ''}" onClick=${mark}>
      <img src=${`/api/preview/${at}?px=1600`} alt="" />
      ${refs.map((r, i) => html`<span key=${i} class="refdot" style=${`left:${r.x * 100}%;top:${r.y * 100}%`}></span>`)}
    </div></div>
    <div class="row wrap small"><span class="grow muted">${note}</span>
      <button class="btn small ${marking ? 'primary' : ''}" onClick=${() => setMarking(!marking)}>${marking ? '點大圖上的主角…' : '在這張標出主角'}</button></div>
    <div class="ptiles burststrip">${b.frames.map((ph) => {
      const q = by[ph];
      return html`<div key=${ph} class="ptile ${q.shared ? 'on' : q.mine === 'drop' ? 'drop' : ''} ${ph === at ? 'cur' : ''}" title=${q.time}>
        <img loading="lazy" src=${thumb(ph)} alt="" onClick=${() => setAt(ph)} />
        <span class="score">${Math.round(q.score)}</span>
        <span class="tags">${q.blur === 'blurry' && html`<span class="chip bad">糊</span>`}${q.look && q.look.eyes_closed && html`<span class="chip bad">閉眼</span>`}
          ${q.look && q.look.best && html`<span class="chip local">最好</span>`}</span></div>`;
    })}</div>
  <//>`;
}

// Picking the subject: a frame from each burst, race by race; click on them in the large picture.
function RefPicker({ x, who, onClose, onAdd }) {
  const sx = x.sport;
  const mine = sx.bursts.filter((b) => b.subject);
  const [k, setK] = useState(mine.length ? mine[0].part : Math.max(x.segments.length - 1, 0));
  const [at, setAt] = useState(null);
  const [boxes, setBoxes] = useState([]);
  useEffect(() => { setBoxes([]); if (at) api(`/photos/${at}/faces`).then(setBoxes).catch(() => setBoxes([])); }, [at]);
  const bs = sx.bursts.filter((b) => b.part === k);
  const add = (px, py) => onAdd({ photo_id: at, x: px, y: py });
  const click = (e) => {
    const r = e.currentTarget.getBoundingClientRect();
    add((e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height);
  };
  const refs = sx.refs.filter((r) => r.photo_id === at);
  return html`<${Dialog} wide title=${`挑${who}的照片`} sub=${`選一場，點一串打開大圖，再點${who}的臉（有框的是找到的臉）或身上。點 3 到 5 張不同場、不同角度的。`} onClose=${onClose}
    footer=${html`<span class="small muted grow">已經點了 ${sx.refs.length} 張</span><button class="btn primary" onClick=${onClose}>完成</button>`}>
    <div class="seg" style="margin-bottom:8px;flex-wrap:wrap">${x.segments.map((s, j) => html`<button key=${j} class=${j === k ? 'on' : ''} onClick=${() => { setK(j); setAt(null); }}>${s.title}</button>`)}</div>
    <div class="ptiles burststrip pickgrid">${bs.map((b) => html`<div key=${b.k} class="ptile on ${b.frames.includes(at) ? 'cur' : ''}" title=${`${b.n} 張`}>
      <img loading="lazy" src=${thumb(b.shown)} alt="" onClick=${() => setAt(b.shown)} />
      ${b.subject && html`<span class="mine">★</span>`}</div>`)}</div>
    ${at && html`<div class="burstwrap pickbig"><div class="burstbig marking" onClick=${click}>
      <img src=${`/api/preview/${at}?px=1600`} alt="" />
      ${boxes.map((f) => html`<span key=${f.id} class="facebox ${f.known ? '' : 'small'}" title=${f.known ? `點這張臉當成${who}` : '這張臉太小，認不出是誰'}
        style=${`left:${f.x * 100}%;top:${f.y * 100}%;width:${f.w * 100}%;height:${f.h * 100}%`}
        onClick=${(e) => { e.stopPropagation(); add(f.x + f.w / 2, f.y + f.h / 2); }}></span>`)}
      ${refs.map((r, i) => html`<span key=${i} class="refdot" style=${`left:${r.x * 100}%;top:${r.y * 100}%`}></span>`)}
    </div></div>`}
    ${!at && html`<p class="small muted">點上面的一串。</p>`}
  <//>`;
}

function Race({ x, setX, load, base, onDeleted }) {
  const { status, startJob, go } = useApp();
  const [open, setOpen] = useState(null);
  const [zip, setZip] = useState(false);
  const [est, setEst] = useState(null);
  const [picking, setPicking] = useState(false);
  const [pickFolder, folderDlg] = usePickFolder();
  useEffect(() => { if (x.shared) api(base + '/estimate').then(setEst).catch(() => setEst(null)); }, [x.shared, x.spec.px, x.spec.quality]);
  const local = status ? status.local : {};
  const sp = x.spec;
  const sx = x.sport;
  const call = (path, body, method) => api(base + path, { method: method || 'POST', body: body || {} }).then((r) => { setX(r); return r; }).catch(fail);
  const spec = (patch) => call('', { spec: patch }, 'PUT');
  const who = sx.who;
  const pending = x.retouch.pending.length;
  const scanned = x.faces.scanned === x.faces.total && x.faces.total > 0;
  const subjBursts = sx.bursts.filter((b) => b.subject);
  const unread = sx.bursts.filter((b) => !b.read && !b.dropped);
  const decide = (action) => call('/retouch/decide', { action }).then((r) => r && toast(action === 'accept' ? `套用了 ${r.done} 張的後製。原始檔沒有變動。` : '已略過這些提案。'));
  const rename = (k, title) => title.trim() && call(`/parts/${k}`, { title }, 'PUT');
  const plain = (r) => ({ photo_id: r.photo_id, x: r.x, y: r.y });
  const addRef = (r) => (sx.refs.some((q) => q.photo_id === r.photo_id && Math.abs(q.x - r.x) < 0.03 && Math.abs(q.y - r.y) < 0.03)
    ? toast('這裡已經點過了。') : spec({ refs: [...sx.refs.map(plain), r] }).then((y) => y && toast(y.sport.refs[y.sport.refs.length - 1].face_id
    ? `標好了：認出${who}的臉 ${y.sport.found.faces} 張。` : `標好了。這裡沒有找到夠大的臉，評估時會給地端模型看${who}的衣服和身形。`)));
  const dropRef = (i) => spec({ refs: sx.refs.filter((_, j) => j !== i).map(plain) });
  const pack = async () => {
    const dest = await pickFolder('照片要放在哪裡？', '放在這裡');
    if (dest) startJob(base + '/package', { dest, zip });
  };
  const remove = async () => {
    if (!window.confirm(`刪除「${x.name}」？照片、人臉的名字和已經輸出的資料夾都不受影響。`)) return;
    try { await api(base, { method: 'DELETE' }); onDeleted(); } catch (e) { fail(e); }
  };
  const sec = Math.max(unread.length, 0) * 12;
  return html`
    <div class="page-head"><div class="grow"><a class="small" onClick=${() => go('party')}>← 所有聚會</a>
      <h1><span class="chip local">運動比賽</span> ${x.name}</h1><span class="sub">${x.events.map((e) => `${e.title}（${day(e.start_ts)}）`).join('、')}・${n0(x.photos.length)} 張・${sx.bursts.length} 串連拍（每串中位數 ${sx.median_burst} 張）・${x.segments.length} 場</span></div>
      <a class="small faint" onClick=${remove}>刪除</a></div>

    <${Step} ix="1" kind="local" done=${scanned} title="找人臉、分串分場" hint=${html`依拍攝時間（含相機記錄的幾分之一秒）把連拍切成一串一串，停了幾分鐘的地方切成不同場；同時在這台電腦上找出照片裡的臉並分組，下一步才能指定主角。
      一千張大約幾分鐘，照片不會離開這台電腦。`}
      action=${html`<button class="btn local" onClick=${() => startJob(base + '/prepare', { faces: true, look: false })}>${scanned ? '重新分組' : '開始'}</button>`}>
      <div class="row wrap small muted"><span>人臉：${x.faces.scanned} / ${x.faces.total} 張已找${x.faces.ready ? '' : '（第一次會下載約 39 MB 的人臉模型）'}</span>
        <span>${sx.bursts.length} 串・${x.segments.length} 場</span></div>
    <//>

    <${Step} ix="2" done=${sx.refs.length > 0} title=${`主角：${who}`} hint=${html`挑幾張${who}清楚的照片，在照片上點他（點臉或身上都可以）。程式拿你點到的臉當成${who}的樣子，只有跟這幾張臉夠像的才算是${who}，不會沿用其他聚會取的名字，也不靠自動分好的人臉組。
      最好點 3 到 5 張不同場、不同角度的；背號或衣服清楚的也有用，地端模型評估時會一起看。`}
      action=${html`<button class="btn local" onClick=${() => setPicking(true)}>挑${who}的照片</button>`}>
      <div class="row wrap top gap-l"><div class="field" style="width:160px"><span>怎麼稱呼</span><input type="text" value=${sp.who} placeholder="主角" onChange=${(e) => spec({ who: e.target.value })} /></div>
        ${!scanned && html`<p class="small muted grow" style="align-self:flex-end">先做第 1 步找人臉，點到的臉才認得出來。</p>`}</div>
      ${sx.refs.length > 0 && html`<div class="row wrap">${sx.refs.map((r, i) => html`<div class="refthumb ${r.face_id ? 'face' : ''}" key=${i} title=${r.known ? '' : '這裡沒有找到夠大的臉，只會給地端模型看衣服和身形'}>
          ${r.face_id ? html`<img src=${`/api/faces/${r.face_id}.jpg`} alt="" />` : html`<img src=${thumb(r.photo_id)} alt="" /><span class="refdot" style=${`left:${r.x * 100}%;top:${r.y * 100}%`}></span>`}
          <a class="x" title="拿掉" onClick=${() => dropRef(i)}>×</a></div>`)}</div>
        <p class="small">認出${who}的臉 ${sx.found.faces} 張，在 ${sx.found.photos} 張照片、${sx.found.bursts} 串連拍裡${sx.nots ? `（你排除了 ${sx.nots} 張臉）` : ''}。臉被擋住、轉開或太小的，評估時由地端模型對照${who}的樣子再找一次。</p>`}
      ${sx.review.length > 0 && html`<p class="small muted">下面是最沒把握的幾張，不是${who}的按「不是」，程式會把像這張的臉也排除。</p>
        <div class="facegrid">${sx.review.map((f) => html`<div key=${f.face_id} class="face"><img src=${`/api/faces/${f.face_id}.jpg`} alt="" title=${`相似度 ${f.sim}`} />
          <button class="btn small" onClick=${() => spec({ nots: [...sp.nots, f.face_id] })}>不是</button></div>`)}</div>`}
    <//>

    <${Step} ix="3" kind="local" done=${x.shared > 0 && !unread.length} title=${`挑照片：${x.shared} 張`} hint=${html`地端模型每串看一次：一張全景、最好的 ${3} 張各放大到跑者、加上${who}的樣子，判斷哪張最清楚、動作最好、${who}在不在裡面。追焦時背景的流線不算模糊。
      ${who}那場每一串都看；其他場只看最有希望的幾串，每場留 ${sp.others} 串。${unread.length ? `還有 ${unread.length} 串沒看，${local.ok ? `大約 ${Math.ceil(sec / 60)} 分鐘` : '地端模型目前沒有連上'}。` : ''}`}
      action=${html`<div class="row"><div class="field" style="width:120px"><span>其他場各留</span><input type="number" min="0" max="20" value=${sp.others} onChange=${(e) => spec({ others: +e.target.value }).then(() => call('/choose'))} /></div>
        <button class="btn local" onClick=${() => startJob(base + '/prepare', { faces: true, look: true })}>評估並挑選</button></div>`}>
      <p class="small muted">${subjBursts.length ? `${who}出現在 ${subjBursts.length} 串裡，每串留一張。` : `還沒找到${who}的連拍。`}點一串打開，換成別張或整串不要；你選的會一直照你的意思。</p>
      ${x.segments.map((s, k) => {
        const bs = sx.bursts.filter((b) => b.part === k);
        return html`<div class="part" key=${k}>
          <div class="row"><input type="text" class="title" value=${s.title} onChange=${(e) => rename(k, e.target.value)} />
            <span class="small muted">${bs.length} 串・${s.n} 張・留 ${bs.reduce((a, b) => a + b.shared, 0)} 張${bs.some((b) => b.subject) ? `・${who}在這場` : ''}</span></div>
          <div class="ptiles">${bs.map((b) => {
            const p = x.photos.find((q) => q.photo_id === b.shown);
            return html`<div key=${b.k} class="ptile ${b.shared ? 'on' : b.dropped ? 'drop' : ''}" title=${[p.time, p.look && p.look.caption, p.why && `選它：${p.why}`].filter(Boolean).join('\n')}>
              <img loading="lazy" src=${thumb(b.shown)} alt="" onClick=${() => setOpen(b)} />
              <span class="score">${b.n} 張</span>
              ${b.subject && html`<span class="mine">★ ${who}</span>`}
              <span class="tags">${!b.read && html`<span class="chip">未評</span>`}${b.dropped && html`<span class="chip bad">不要</span>`}</span></div>`;
          })}</div></div>`;
      })}
    <//>

    <${Step} ix="4" kind="local" done=${x.shared > 0 && !pending && x.retouch.none === 0} title="後製" hint="地端模型替挑好的照片提出修正：曝光、白平衡、水平，保留動感；不修背景的流線，也不裁掉跑者的手腳。提案不會自動套用。"
      action=${html`<button class="btn local" disabled=${!local.ok || !x.shared} onClick=${() => startJob(base + '/retouch')}>提出後製</button>`}>
      <div class="row wrap small"><span>${x.retouch.edited} 張已有後製</span><span>${pending} 張提案等你決定</span><span class="grow"></span>
        ${pending > 0 && html`<button class="btn" onClick=${() => decide('reject')}>全部略過</button><button class="btn primary" onClick=${() => decide('accept')}>全部套用</button>`}</div>
    <//>

    <${Step} ix="5" done=${x.packages.length > 0} title="輸出" hint=${`原始檔不動。輸出的照片依拍攝順序編號，檔名帶場次，${who}的照片另外標上名字；GPS 位置一律移除。`}
      action=${html`<button class="btn primary" disabled=${!x.shared} onClick=${pack}>輸出資料夾</button>`}>
      <div class="row wrap top gap-l">
        <div class="field" style="width:240px"><span>長邊</span><select value=${sp.px} onChange=${(e) => spec({ px: +e.target.value })}>
          ${x.sizes.map((v) => html`<option value=${v}>${v ? `${v} px` : '原尺寸'}・${SIZE_NOTE[v]}</option>`)}</select></div>
        <div class="field" style="width:100px"><span>JPEG 品質</span><input type="number" min="60" max="95" value=${sp.quality} onChange=${(e) => spec({ quality: +e.target.value })} /></div>
        <div class="field" style="width:220px"><span>拍攝資訊</span><select value=${sp.exif} onChange=${(e) => spec({ exif: e.target.value })}>
          ${Object.entries(SPORT_EXIF).map(([k, v]) => html`<option value=${k}>${v}</option>`)}</select></div>
        <label class="check small" style="align-self:flex-end"><input type="checkbox" checked=${zip} onChange=${(e) => setZip(e.target.checked)} /> 另外壓成 zip</label>
      </div>
      <span class="small muted">${est && est.bytes ? `預估 ${x.shared} 張約 ${mb(est.bytes)}。` : ''}保留相機資訊（機身、鏡頭、快門、光圈、ISO）方便日後回顧自己的拍法。</span>
      ${x.packages.length > 0 && html`<div>${[...x.packages].reverse().map((p) => html`<div class="row small pkgrow" key=${p.at}>
        <span class="chip local">精選</span><span>${p.count} 張・${mb(p.bytes)}・長邊 ${p.px} px</span><span class="muted">${when(p.at)}</span>
        <span class="grow mono ellipsis ${p.exists ? '' : 'faint'}" title=${p.folder}>${p.folder}${p.exists ? '' : '（已移走或刪除）'}</span>
        ${p.exists && html`<a onClick=${() => api(base + '/reveal', { body: { at: p.at } }).catch(fail)}>打開資料夾</a>`}</div>`)}</div>`}
    <//>
    ${open && html`<${Burst} x=${x} b=${sx.bursts[open.k]} call=${call} onClose=${() => setOpen(null)} onRef=${addRef} />`}
    ${picking && html`<${RefPicker} x=${x} who=${who} onClose=${() => setPicking(false)} onAdd=${addRef} />`}
    ${folderDlg}`;
}
