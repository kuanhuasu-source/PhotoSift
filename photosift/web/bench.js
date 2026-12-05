// Model evaluation: which installed on-device model does each job best, judged by the external panel.
import { html, useState, useEffect, useCallback, api, fail, toast, useApp, Icon, thumb, n0 } from './ui.js';
import { when } from './seminar.js';

const ROLES = [['annotate', '標註', '描述、標籤、屬性準不準，有沒有編造'], ['judge', '評審', '打分數和評審團一不一致'], ['retouch', '後製建議', '修出來的版本有沒有比原圖好']];
const VAR = { plain: '不帶筆記', notes: '帶研習筆記' };
const fix = (v, d = 2) => (v == null ? '—' : (+v).toFixed(d));

export function Bench() {
  const { status, jobTick, running, startJob, go } = useApp();
  const [d, setD] = useState(null);
  const [sel, setSel] = useState([]);
  const [roles, setRoles] = useState(['annotate', 'judge', 'retouch']);
  const [n, setN] = useState(24);
  const [out, setOut] = useState(null);
  const [open, setOpen] = useState(null);
  const load = useCallback(() => api('/bench').then((r) => {
    setD(r);
    setSel((cur) => (cur.length ? cur : [...new Set([r.annotator, r.judge].filter((m) => r.models.some((x) => x.name === m)))]));
    if (r.history.length) setOpen((o) => o || r.history[0].id);
  }).catch(fail), []);
  useEffect(() => { load(); }, [jobTick]);
  useEffect(() => {
    if (!sel.length || !roles.length) { setOut(null); return; }
    api('/bench/outgoing', { body: { models: sel, n, roles } }).then(setOut).catch(() => setOut(null));
  }, [JSON.stringify(sel), JSON.stringify(roles), n]);
  if (!d) return html`<p class="muted"><span class="spin"></span> 讀取中…</p>`;
  const cloud = status ? status.cloud : {};
  const toggle = (name) => setSel(sel.includes(name) ? sel.filter((x) => x !== name) : sel.length < d.max_models ? [...sel, name] : sel);

  return html`<div class="stack" style="gap:18px">
    <div class="card stack">
      <h2>哪個地端模型最適合你的照片</h2>
      <p class="muted">${'選幾個裝好的地端模型，讓它們用同一批照片做同樣的工作，再請外部模型當評審比較。最後列出每種工作用哪個模型最好，你決定要不要換。'}</p>
      <ul class="plain small muted">
        <li><b>評審</b>${'：評審團的每一位替每張照片打一次分數，平均當作標準答案，看每個地端模型和它多一致。'}</li>
        <li><b>標註與後製</b>${'：排第一的評審看著照片，評每個模型寫的描述和修出來的版本。描述只用字母代稱、修圖版本和原圖打亂，評審不知道是哪個模型。'}</li>
        <li><b>速度和穩定度</b>${'：程式直接量每張花幾秒、輸出格式出錯幾次，不用模型。'}</li>
        <li><b>研習筆記</b>${'：有筆記時，每個模型「帶筆記」和「不帶筆記」各測一次，看出模型本身的能力，也看出筆記對它有沒有用。'}</li>
      </ul>
    </div>

    <div class="card stack">
      <h2>開始一次評估</h2>
      ${d.error ? html`<p class="note">${d.error}</p>` : html`<div class="stack gap-s"><span class="small muted">候選模型（最多 ${d.max_models} 個，只列能看圖的）</span>
        ${d.models.map((m) => html`<label class="opt" key=${m.name}><input type="checkbox" checked=${sel.includes(m.name)} onChange=${() => toggle(m.name)} />
          <span><b>${m.name}</b>　<span class="small muted">${m.size_gb ? `${m.size_gb} GB` : ''}${m.name === d.annotator ? '　現在的標註模型' : ''}${m.name === (d.judge || d.annotator) ? '　現在的評審模型' : ''}</span></span></label>`)}
        <span class="small faint">想加入新模型，先在終端機下載，例如 <code>ollama pull qwen4:35b-a3b</code>，再重新整理這一頁。</span></div>`}
      <div class="row wrap gap-l">
        <div class="stack gap-s"><span class="small muted">要比較的工作</span>
          ${ROLES.map(([k, zh, why]) => html`<label class="opt" key=${k}><input type="checkbox" checked=${roles.includes(k)} onChange=${(e) => setRoles(e.target.checked ? [...roles, k] : roles.filter((x) => x !== k))} />
            <span><b>${zh}</b>　<span class="small muted">${why}</span></span></label>`)}</div>
        <div class="field" style="width:200px"><span>測試照片</span><select value=${n} onChange=${(e) => setN(+e.target.value)}>
          <option value="6">6 張（快速）</option><option value="12">12 張</option><option value="24">24 張（精確）</option></select></div>
      </div>
      ${out && html`<p class="small muted">${`照片從相片庫挑 ${out.photo_ids.length} 張，題材盡量分散，好壞都有。地端要跑 ${n0(out.local_runs)} 次（${out.variants.map((v) => VAR[v]).join('、')}），每次幾秒到幾十秒。`}
        ${`外部：評審團（${out.teachers.join('、') || '還沒有設定'}）打基準分，${out.lead || '—'} 評描述和後製並寫建議，${out.via_cli ? '走訂閱的部分計入訂閱額度；' : ''}估計約 ${n0(out.est_tokens)} tokens。`}
        ${roles.includes('retouch') ? '後製只評前 8 張，因為每個版本都是另一張圖。' : ''}</p>`}
      <div class="row wrap"><button class="btn primary" disabled=${running || !sel.length || !roles.length || !d.teachers.length} onClick=${() => startJob('/bench/run', { models: sel, n, roles })}>
        <${Icon} name="play" size=${14} /> 開始評估</button>
        ${!d.teachers.length && html`<span class="small">還沒有設定外部模型。<a onClick=${() => go('settings')}>前往設定</a></span>`}
        <span class="small muted">中途可以取消。跑的時候不要同時用其他地端模型的功能，速度會被拖慢。</span></div>
    </div>

    ${d.history.length > 0 && html`<div class="card stack"><h2>評估紀錄</h2>
      <div class="row wrap gap-s">${d.history.map((h) => html`<button class="btn sm ${open === h.id ? 'primary' : ''}" key=${h.id} onClick=${() => setOpen(h.id)}>${when(h.created_at)}　${h.models.length} 個模型</button>`)}</div>
      ${open && html`<${Report} key=${open} id=${open} current=${{ annotator: d.annotator, judge: d.judge }} onApplied=${load} />`}</div>`}
  </div>`;
}

function Report({ id, current, onApplied }) {
  const [e, setE] = useState(null);
  useEffect(() => { api('/bench/' + id).then(setE).catch(fail); }, [id]);
  if (!e) return null;
  const p = e.picks;
  const adv = e.advice;
  const ann = (adv && adv.annotator) || (p.annotate && p.annotate.model);
  const jud = (adv && adv.judge) || (p.judge && p.judge.model);
  const apply = async (body) => {
    try { const r = await api('/bench/apply', { body }); toast(`已設定：標註用 ${r.annotator}，評審用 ${r.judge}。`); onApplied(); } catch (err) { fail(err); }
  };
  const row = (r) => `${r.model}${e.rows.some((x) => x.variant === 'notes') ? `（${VAR[r.variant]}）` : ''}`;
  const isBest = (role, r) => p[role] && p[role].model === r.model && p[role].variant === r.variant;
  return html`<div class="stack">
    <p class="small muted">${`${e.photo_ids.length} 張照片，${e.models.length} 個模型；基準分來自 ${e.teachers.length} 位評審，${e.lead} 評描述和後製。花了 ${Math.round(e.seconds / 60)} 分鐘、${n0(e.tokens)} tokens。`}</p>
    ${adv && html`<div class="sugg cloud"><span class="chip cloud">${e.lead} 的建議</span><p><b>${adv.summary}</b></p>
      <ul>${adv.reasons.map((x) => html`<li>${x}</li>`)}</ul>
      ${adv.notebook && html`<p class="small">研習筆記：${adv.notebook}</p>`}
      ${adv.caveats && html`<p class="small muted">${adv.caveats}</p>`}</div>`}
    <div class="row wrap gap-s">
      ${ann && html`<span class="small">標註建議 <b>${ann}</b>${ann === current.annotator ? '（現在就是）' : ''}</span>`}
      ${jud && html`<span class="small">　評審建議 <b>${jud}</b>${jud === current.judge ? '（現在就是）' : ''}</span>`}
      ${(ann && ann !== current.annotator) || (jud && jud !== current.judge) ? html`<button class="btn sm primary" onClick=${() => apply({ annotator: ann, judge: jud })}>採用建議</button>` : ''}
      <span class="small faint">換模型不會動到相片庫和筆記；換了之後，可以用「用現在的筆記重新標註」讓相片庫跟上。</span></div>

    ${e.roles.includes('annotate') && html`<div><h3>標註</h3><div class="scroll-x"><table class="history"><thead><tr><th>模型</th><th>正確（1～5）</th><th>具體（1～5）</th><th>編造</th><th>每張</th><th>失敗</th><th>評審的意見</th></tr></thead>
      <tbody>${e.rows.filter((r) => r.annotate).map((r) => html`<tr class=${isBest('annotate', r) ? 'best' : ''}><td><b>${row(r)}</b>${isBest('annotate', r) ? html` <span class="chip good">最佳</span>` : ''}</td>
        <td class="num">${fix(r.annotate.accuracy)}</td><td class="num">${fix(r.annotate.detail)}</td><td class="num">${r.annotate.invented == null ? '—' : `${Math.round(r.annotate.invented * 100)}%`}</td>
        <td class="num">${fix(r.annotate.sec, 1)} 秒</td><td class="num">${r.annotate.failed}/${r.annotate.n}</td><td class="small muted">${r.annotate.notes.slice(0, 2).join('；')}</td></tr>`)}</tbody></table></div></div>`}
    ${e.roles.includes('judge') && html`<div><h3>評審</h3><div class="scroll-x"><table class="history"><thead><tr><th>模型</th><th>排序一致度</th><th>平均分差</th><th>整體偏高／偏低</th><th>每張</th><th>失敗</th></tr></thead>
      <tbody>${e.rows.filter((r) => r.judge).map((r) => html`<tr><td><b>${row(r)}</b>${isBest('judge', r) ? html` <span class="chip good">最佳</span>` : ''}</td>
        <td class="num">${fix(r.judge.rank)}</td><td class="num">${fix(r.judge.gap, 1)} 分</td><td class="num">${r.judge.bias == null ? '—' : `${r.judge.bias > 0 ? '+' : ''}${fix(r.judge.bias, 1)}`}</td>
        <td class="num">${fix(r.judge.sec, 1)} 秒</td><td class="num">${r.judge.failed}/${r.judge.n}</td></tr>`)}</tbody></table></div>
      <p class="small faint">排序一致度 1 是和評審團排出完全一樣的順序，0 是毫無關係。照片不多時，0.1 以內的差距多半是雜訊。</p></div>`}
    ${e.roles.includes('retouch') && html`<div><h3>後製建議</h3><div class="scroll-x"><table class="history"><thead><tr><th>模型</th><th>比原圖</th><th>變好／變差</th><th>每張</th><th>失敗</th></tr></thead>
      <tbody>${e.rows.filter((r) => r.retouch).map((r) => html`<tr><td><b>${row(r)}</b>${isBest('retouch', r) ? html` <span class="chip good">最佳</span>` : ''}</td>
        <td class="num">${r.retouch.gain == null ? '—' : `${r.retouch.gain > 0 ? '+' : ''}${fix(r.retouch.gain, 1)} 分`}</td><td class="num">${r.retouch.better}／${r.retouch.worse}（評了 ${r.retouch.judged} 張）</td>
        <td class="num">${fix(r.retouch.sec, 1)} 秒</td><td class="num">${r.retouch.failed}/${r.retouch.n}</td></tr>`)}</tbody></table></div></div>`}
    <details><summary class="small muted" style="cursor:pointer">測試用的 ${e.photo_ids.length} 張照片</summary>
      <div class="row wrap gap-s" style="margin-top:8px">${e.photo_ids.map((pid) => html`<img class="mini" loading="lazy" src=${thumb(pid)} alt="" style="width:72px;height:48px;object-fit:cover;border-radius:4px" />`)}</div></details>
  </div>`;
}
