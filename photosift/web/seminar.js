// The seminar: the on-device model and a panel of external models critique the user's picks twice,
// and the on-device model keeps a short notebook of what it learned.
import { html, useState, useEffect, useCallback, api, fail, toast, useApp, Icon, Dialog, thumb, n0 } from './ui.js';
import { PhotoViewer, AnnotateDialog } from './library.js';

export const when = (ts) => new Date(ts * 1000).toLocaleDateString('zh-TW');
const SOURCE = { seminar: '研習後它自己寫的', teacher: '直接採用評審的建議', user: '你手動編輯', masters: '研讀大師作品後寫的' };
const VERDICT = { better: ['更接近評審團', 'good'], worse: ['沒有更接近', 'bad'], same: ['差不多', ''] };
const rank = (v) => (v == null ? '—' : v.toFixed(2));
const gap = (v) => (v == null ? '—' : v.toFixed(1));
const signed = (v) => (v == null ? '—' : (v > 0 ? '+' : '') + v.toFixed(1));

export function Seminar() {
  const { status, jobTick, running, startJob, go } = useApp();
  const [o, setO] = useState(null);
  const [n, setN] = useState(8);
  const [open, setOpen] = useState(null); // which past seminar is shown
  const [chosen, setChosen] = useState(null); // photos the user picked by hand; null lets the app choose
  const [picking, setPicking] = useState(false);
  const load = useCallback(() => api(`/seminar?n=${n}${chosen ? `&ids=${chosen.join(',')}` : ''}`).then(setO).catch(fail), [n, chosen]);
  useEffect(() => { load(); }, [jobTick, n, chosen]);
  useEffect(() => { setOpen(null); setChosen(null); }, [jobTick]); // a seminar just finished: show the newest, choose afresh
  useEffect(() => { // coming back from the library after picking more photos: show them without a reload
    const again = () => { if (!document.hidden) load(); };
    window.addEventListener('focus', again);
    document.addEventListener('visibilitychange', again);
    return () => { window.removeEventListener('focus', again); document.removeEventListener('visibilitychange', again); };
  }, [load]);
  if (!o) return null;
  const local = status ? status.local : {};
  const out = o.outgoing;
  const last = o.sessions[o.sessions.length - 1];
  const shown = open || (last && last.id);
  const enough = out.photo_ids.length >= 2;
  const reachable = out.teachers.some((t) => t.ready);
  const ready = enough && reachable;

  return html`<div class="stack" style="gap:18px">
    <div class="card stack">
      <h2>讓地端模型跟外部模型一起看你挑的照片</h2>
      <p class="muted">${'每一場研習不帶任何比賽或展覽的目的，單純評價照片本身：兩邊先各自評一輪，交換評語後再評一輪；'
        + '接著由外部評審讀地端模型第二輪的評語，寫一份給它的建議；地端模型讀完，把學到的寫進自己的評審筆記。'
        + '筆記之後會放在它每一次評審的提示裡，所以它會一場一場累積。'}</p>
      <${Notebook} o=${o} reload=${load} />
    </div>

    <div class="card stack">
      <h2>開一場研習</h2>
      ${chosen
        ? html`<div class="row wrap"><span class="muted">這次討論你自己選的 ${out.photo_ids.length} 張</span>
            <button class="btn sm" onClick=${() => setPicking(true)}>重新選</button>
            <a class="small" onClick=${() => setChosen(null)}>改回自動挑選</a></div>`
        : html`<div class="row wrap"><span class="muted">這次討論</span>
            <div class="seg">${[4, 6, 8, 10, 12].map((k) => html`<button class=${n === k ? 'on' : ''} onClick=${() => setN(k)}>${k} 張</button>`)}</div>
            <button class="btn sm" onClick=${() => setPicking(true)}>自己選照片</button>
            <a class="small" title="剛在圖庫挑了新照片，按這裡更新" onClick=${load}>重新整理</a></div>`}
      ${out.photo_ids.length > 0 && html`<div class="minis marked">${out.photo_ids.map((pid) => html`<span key=${pid}>
        <img loading="lazy" src=${thumb(pid)} alt="" />
        ${out.studied[pid] ? html`<i title=${`這張已經在 ${out.studied[pid]} 場研習裡討論過`}>研習過 ${out.studied[pid]} 次</i>` : html`<i class="new">新</i>`}</span>`)}</div>`}
      ${!chosen && html`<p class="small ${out.photo_ids.length && out.fresh < out.photo_ids.length ? '' : 'muted'}">${
        o.picks < 2 ? '自動挑選用的是你在圖庫按 P 挑選的照片，目前不到兩張。可以到圖庫多挑幾張（好的、普通的都放一些，模型才看得出差別），或按「自己選照片」直接從整個相片庫選。'
        : out.fresh === out.photo_ids.length ? `從你挑選的 ${o.picks} 張裡取了還沒研習過的；還有 ${out.picks_fresh - out.fresh} 張沒研習過的留給之後。連拍只取一張。`
        : out.fresh > 0 ? `你挑選的 ${o.picks} 張裡只剩 ${out.fresh} 張沒研習過，其餘 ${out.photo_ids.length - out.fresh} 張是研習次數最少的。想全部用新照片，可以到圖庫多挑幾張，或按「自己選照片」。`
        : `你挑選的 ${o.picks} 張都已經研習過了，這幾張是研習次數最少的。重複討論同一批照片學不到新東西，建議到圖庫多挑幾張，或按「自己選照片」從整個相片庫選。`}</p>`}
      <div>
        <h3>評審團</h3>
        <table><tbody>${out.teachers.map((t) => html`<tr>
          <td style="width:70px"><b>${t.label}</b></td><td>${t.name}${t.lead ? html` <span class="chip cloud">負責寫建議</span>` : ''}
            ${!t.ready ? html` <span class="chip bad">${t.access === 'cli' ? '找不到這個命令列工具' : '還沒有設定 API key'}</span>` : ''}</td>
          <td class="num muted" style="white-space:nowrap">${enough && t.ready ? `約 ${n0(t.est_tokens)} tokens` : ''}</td></tr>`)}</tbody></table>
        <p class="small muted" style="margin-top:8px">評審彼此只看得到「評審甲、乙」這樣的代號。可以放不同家的模型，也可以放同一個模型的不同 effort 來比較。
          <a onClick=${() => go('settings')}>到設定調整評審團</a></p>
      </div>
      <div class="row wrap">
        <button class="btn primary" disabled=${running || !ready || !local.ok} title=${local.ok ? '' : local.error}
          onClick=${() => startJob('/seminar/run', { photo_ids: out.photo_ids, n })}><${Icon} name="cloud" size=${14} /> 開始研習</button>
        ${!enough && html`<span class="small faint">至少要兩張照片。</span>`}
        ${enough && !reachable && html`<span class="small faint">評審團裡沒有一位可以連上，請先到設定填入 API key 或安裝命令列工具。</span>`}
        ${ready && html`<span class="small muted">會把這 ${out.photo_ids.length} 張縮小到 ${out.image_px}px 送給每一位評審，第二輪只再送一張縮圖總表。
          合計約 ${n0(out.est_tokens)} tokens（不含模型思考用掉的）。地端模型要評三輪，照片多時需要幾分鐘。</span>`}
        ${!local.ok && html`<span class="small faint">地端模型還沒連上，研習需要它。</span>`}
      </div>
    </div>

    ${o.sessions.length > 0 && html`<div class="card stack">
      <h2>進步紀錄</h2>
      <p class="small muted">${'每一場的「獨自評分」是地端模型還沒看到任何評審意見、只帶著當時的筆記評出來的，所以它就是前面幾場筆記的考試。'
        + '排序一致度 1 代表它和評審團把照片排成一樣的順序；分差是每個面向平均差幾分。照片每場不同，兩三場的起伏不代表什麼，要看趨勢。'}</p>
      <div class="scroll-x"><table class="history"><thead><tr><th>場次</th><th>照片</th><th>評審團</th><th>當時的筆記</th><th>獨自評分：排序一致度</th><th>分差</th><th>同一批複習</th><th>tokens</th><th></th></tr></thead>
        <tbody>${o.sessions.map((s, i) => html`<tr class=${shown === s.id ? 'sel' : ''}>
          <td>第 ${i + 1} 場　<span class="muted">${when(s.created_at)}</span></td><td class="num">${s.photos}</td>
          <td class="small">${s.teachers.join('、')}</td><td class="num">${s.had_rules ? `${s.had_rules} 條` : '還沒有'}</td>
          <td class="num">${rank(s.r1.rank)}</td><td class="num">${gap(s.r1.gap)}</td>
          <td>${s.retest ? html`<span class="chip ${VERDICT[s.retest.verdict][1]}">${VERDICT[s.retest.verdict][0]}</span>` : html`<span class="faint">—</span>`}
            ${!s.adopted ? html` <span class="small faint">筆記未採用</span>` : ''}</td>
          <td class="num">${n0(s.tokens)}</td>
          <td><a onClick=${() => setOpen(s.id)}>${shown === s.id ? '顯示中' : '看紀錄'}</a></td></tr>`)}</tbody></table></div>
    </div>`}

    ${picking && html`<${PhotoPicker} max=${o.max_photos} start=${out.photo_ids} onClose=${() => setPicking(false)}
      onDone=${(ids) => { setChosen(ids); setPicking(false); }} />`}
    ${shown && html`<${Session} key=${shown + ':' + jobTick} sid=${shown} index=${o.sessions.findIndex((s) => s.id === shown) + 1}
      activeId=${o.knowledge.id} reload=${load} />`}
  </div>`;
}

// Choosing the photos by hand. Each one shows whether it has been discussed before.
export function PhotoPicker({ max, start, onClose, onDone, base = '/seminar' }) {
  const [source, setSource] = useState('picks');
  const [list, setList] = useState(null);
  const [sel, setSel] = useState(start || []);
  const [fresh, setFresh] = useState(false);
  useEffect(() => { setList(null); api(`${base}/choices?source=${source}`).then(setList).catch(fail); }, [source]);
  const toggle = (pid) => setSel((cur) => (cur.includes(pid) ? cur.filter((v) => v !== pid) : cur.length < max ? [...cur, pid] : cur));
  const shown = (list || []).filter((p) => !fresh || !p.studied || sel.includes(p.photo_id));
  const unseen = (list || []).filter((p) => !p.studied).length;
  return html`<${Dialog} wide title="選這場研習要討論的照片" sub=${`好的、普通的都放一些，模型才看得出差別。2 到 ${max} 張。`} onClose=${onClose}
    footer=${html`<span class="small muted grow">已選 ${sel.length} 張${sel.length >= max ? `（最多 ${max} 張）` : ''}</span>
      ${sel.length > 0 && html`<a class="small" onClick=${() => setSel([])}>全部取消</a>`}
      <button class="btn" onClick=${onClose}>取消</button>
      <button class="btn primary" disabled=${sel.length < 2} onClick=${() => onDone(sel)}>用這 ${sel.length} 張</button>`}>
    <div class="row wrap" style="margin-bottom:10px">
      <div class="seg"><button class=${source === 'picks' ? 'on' : ''} onClick=${() => setSource('picks')}>我挑選的</button>
        <button class=${source === 'all' ? 'on' : ''} onClick=${() => setSource('all')}>整個相片庫</button></div>
      <label class="check small"><input type="checkbox" checked=${fresh} onChange=${(e) => setFresh(e.target.checked)} /> 只看還沒研習過的</label>
      <span class="small muted grow">${list ? `${list.length} 張，其中 ${unseen} 張還沒研習過，排在前面。${source === 'all' ? '連拍只列最好的一張，依分數排序。' : ''}` : ''}</span>
    </div>
    ${!list && html`<div class="row muted"><span class="spin"></span> 讀取中…</div>`}
    <div class="pickgrid">${shown.map((p) => html`<div key=${p.photo_id} class=${sel.includes(p.photo_id) ? 'on' : ''} title=${p.caption} onClick=${() => toggle(p.photo_id)}>
      <img loading="lazy" src=${thumb(p.photo_id)} alt="" />
      ${sel.includes(p.photo_id) && html`<b>${sel.indexOf(p.photo_id) + 1}</b>`}
      <span class="chip ${p.studied ? '' : 'fresh'}">${p.studied ? `研習過 ${p.studied} 次` : '還沒研習過'}</span>
      ${p.picked && source === 'all' && html`<i title="你在圖庫挑選過">P</i>`}</div>`)}</div>
    ${list && shown.length === 0 && html`<p class="muted">${source === 'picks' ? (list.length ? '你挑選的照片都研習過了。切到「整個相片庫」，或到圖庫再挑幾張。' : '還沒有挑選任何照片。切到「整個相片庫」直接選，或到圖庫在照片上按 P。')
      : '沒有符合的照片。'}</p>`}
  <//>`;
}

// A rule as the notebook holds it. Records written before rules carried conditions hold plain sentences.
export const asRule = (r) => (typeof r === 'string' ? { text: r, when: '', when_en: '' } : r);

export function RuleText({ r }) {
  return html`${r.when_en && r.when ? html`<span class="chip">${r.when}</span> ` : ''}${r.text}`;
}

const NOTES = {
  judge: { title: '地端模型的評審筆記', empty: '還沒有筆記。開一場研習，地端模型就會寫下第一批。', hint: '例如：先找出主體；主體一眼看不出來才算缺點',
    about: '評審一張照片時，程式會把通用的原則和符合那張照片的特定原則放進地端模型的提示，用在比賽的地端初選、大師模式的單張講評，以及下一場研習的第一輪；大量標註時不會用到，分數才不會前後不一。' },
  retouch: { title: '地端模型的後製筆記', empty: '還沒有筆記。開一場後製研習，地端模型就會寫下第一批。', hint: '例如：逆光、主體在暗部時先提亮暗部，不要拉整體曝光',
    about: '地端模型替一張照片決定後製時，程式會把通用的原則和符合那張照片的特定原則放進它的提示：修圖畫面的「請地端模型建議」和下一場後製研習都會用到。' },
};

export function Notebook({ o, reload, kind = 'judge' }) {
  const N = NOTES[kind];
  const q = kind === 'judge' ? '' : `?kind=${kind}`;
  const k = o.knowledge;
  const rules = k.rules.map(asRule);
  const inPrompt = new Set(o.in_prompt);
  const general = rules.filter((r) => !r.when_en);
  const specific = rules.filter((r) => r.when_en);
  const [edit, setEdit] = useState(null); // { id, text } for the rule being reworded; id 0 is a new one
  const [annotating, setAnnotating] = useState(false);
  const { status, running, go } = useApp();
  const save = async (next, msg = '筆記已更新。') => {
    try { await api('/seminar/knowledge' + q, { method: 'PUT', body: { rules: next } }); setEdit(null); reload(); toast(msg); } catch (e) { fail(e); }
  };
  const restore = async (v) => {
    try { await api(`/seminar/knowledge/${v.id}/restore${q}`, { method: 'POST' }); reload(); toast('已改用這一版。'); } catch (e) { fail(e); }
  };
  const commit = () => {
    const text = edit.text.trim();
    if (!text) return setEdit(null);
    save(edit.id ? rules.map((r) => (r.id === edit.id ? { ...r, text } : r)) : [...rules, text]);
  };
  const row = (r) => html`<li key=${r.id} class=${!r.when_en && !inPrompt.has(r.id) ? 'spare' : ''}>
    ${edit && edit.id === r.id
      ? html`<div class="row gap-s"><input type="text" class="grow" maxlength=${o.rule_len} value=${edit.text} onInput=${(e) => setEdit({ ...edit, text: e.target.value })}
            onKeyDown=${(e) => e.key === 'Enter' && commit()} />
          <button class="btn primary sm" onClick=${commit}>儲存</button><button class="btn sm" onClick=${() => setEdit(null)}>取消</button></div>`
      : html`<${RuleText} r=${r} />
          ${r.pin ? html` <span class="chip local">釘選</span>` : ''}${!r.when_en && !inPrompt.has(r.id) ? html` <span class="chip" title="通用原則超過 ${o.general_in_prompt} 條時，提示裡只放釘選的和最近的">備用</span>` : ''}
          <span class="tools">
            ${!r.when_en ? html`<a onClick=${() => save(rules.map((x) => (x.id === r.id ? { ...x, pin: !x.pin } : x)), r.pin ? '已取消釘選。' : '已釘選，它會一直放在提示裡。')}>${r.pin ? '取消釘選' : '釘選'}</a>` : ''}
            <a onClick=${() => setEdit({ id: r.id, text: r.text })}>改寫</a>
            <a onClick=${() => save(rules.filter((x) => x.id !== r.id), '已刪除這一條，之前的版本裡還找得到。')}>刪除</a></span>`}
  </li>`;
  return html`<div class="notebook">
    <div class="row"><h3 class="grow">${N.title}　${rules.length ? `共 ${rules.length} 條` : ''}
      ${k.id ? html`　<span class="faint">${SOURCE[k.source] || ''}　${when(k.created_at)}</span>` : ''}</h3>
      ${!edit && html`<button class="btn sm" onClick=${() => setEdit({ id: 0, text: '' })}>自己加一條</button>`}</div>
    ${rules.length === 0 && !edit && html`<p class="muted">${N.empty}</p>`}
    ${general.length > 0 && html`<div><h4>每張照片都適用（${general.length} 條${general.length > o.general_in_prompt ? `，提示裡放其中 ${o.general_in_prompt} 條` : ''}）</h4>
      <ol class="rules">${general.map(row)}</ol></div>`}
    ${specific.length > 0 && html`<div><h4>特定照片才適用（${specific.length} 條，每張照片挑符合的，最多 ${o.specific_in_prompt} 條）</h4>
      <ol class="rules">${specific.map(row)}</ol></div>`}
    ${edit && edit.id === 0 && html`<div class="row gap-s"><input type="text" class="grow" maxlength=${o.rule_len} value=${edit.text} placeholder=${N.hint}
        onInput=${(e) => setEdit({ ...edit, text: e.target.value })} onKeyDown=${(e) => e.key === 'Enter' && commit()} />
      <button class="btn primary sm" onClick=${commit}>加入</button><button class="btn sm" onClick=${() => setEdit(null)}>取消</button></div>`}
    ${rules.length > 0 && html`
      ${k.reflection && html`<p class="small muted">它最近一次的心得：「${k.reflection}」</p>`}
      <p class="small faint">${'筆記會一直累積：每場研習只新增幾條、改寫指定的幾條，其餘不動。' + N.about + '每場研習後它會帶著新筆記再做一次，變差的那一場不會自動採用。'}</p>
      ${kind === 'judge' && html`<div class="row wrap gap-s"><button class="btn local sm" disabled=${running || !(status && status.local.ok)} onClick=${() => setAnnotating(true)}>
          <${Icon} name="chip" size=${13} /> 用現在的筆記重新標註相片庫</button>
        <span class="small muted">相片庫裡每張照片的分數和屬性，是標註當時的筆記決定的。筆記改了之後，可以讓地端模型把受影響的照片重新看一遍，不花 token。</span></div>`}
      ${kind === 'retouch' && html`<div class="row wrap gap-s"><button class="btn local sm" onClick=${() => go('mentor', 'batch')}>
          <${Icon} name="chip" size=${13} /> 用現在的筆記替相片庫提出後製</button>
        <span class="small muted">讓地端模型帶著這份筆記，替多張照片提出後製；每一張都列出前後對照，由你決定採不採用。不花 token。</span></div>`}
      ${annotating && html`<${AnnotateDialog} start="stale" onClose=${() => setAnnotating(false)} />`}`}
    ${o.versions.filter((v) => !v.active).length > 0 && !edit && html`<details>
      <summary class="small muted" style="cursor:pointer">其他版本（${o.versions.filter((v) => !v.active).length}）</summary>
      <div class="stack gap-s" style="margin-top:8px">${o.versions.filter((v) => !v.active).map((v) => html`<div class="version">
        <div class="row"><span class="small muted grow">${when(v.created_at)}　${SOURCE[v.source] || v.source}　${v.rules.length} 條</span>
          <button class="btn ghost sm" onClick=${() => restore(v)}>改用這一版</button></div>
        <ol class="rules small">${v.rules.map(asRule).map((r) => html`<li><${RuleText} r=${r} /></li>`)}</ol></div>`)}</div></details>`}
  </div>`;
}

function Session({ sid, index, activeId, reload }) {
  const [s, setS] = useState(null);
  const [view, setView] = useState(null);
  useEffect(() => { api('/seminar/' + sid).then(setS).catch(fail); }, [sid]);
  if (!s) return null;
  const live = s.teachers.filter((t) => !t.error);
  const dropped = s.teachers.filter((t) => t.error);
  const several = live.length > 1;
  const use = async (kid, msg) => {
    try { await api(`/seminar/knowledge/${kid || 0}/restore`, { method: 'POST' }); reload(); toast(msg); } catch (e) { fail(e); }
  };
  const inUse = activeId === s.knowledge_after; // this seminar's notebook is the one the model is using now
  const canAdopt = !inUse && (activeId || null) === (s.knowledge_before || null); // nothing has changed since this seminar
  const before = (s.rules_before || []).map(asRule);
  const after = (s.rules_after || []).map(asRule);
  const added = (s.added || after.filter((r) => !before.some((x) => x.text === r.text))).map(asRule);
  const revised = s.revised || [];
  const rt = s.retest;

  return html`<div class="stack" style="gap:18px">
    <div class="card stack">
      <h2>第 ${index} 場的評審比較</h2>
      <p class="small muted">同一批照片、同一份題目，第一輪各自獨立評分的結果。${several
        ? '「和其他評審」是它跟其餘評審平均的比較：排序一致度高、分差小，代表它的判斷有共識；分數範圍窄代表它把照片都打得差不多，沒有鑑別度。'
        : '只有一位評審時無法互相比較；到設定把另一個模型或另一個 effort 加進評審團，就能在這裡並排比較。'}</p>
      <div class="scroll-x"><table class="compare"><thead><tr><th></th><th>模型</th><th>平均</th><th>分數範圍</th>
        ${several ? html`<th>和其他評審：排序</th><th>分差</th><th>偏高/偏低</th>` : ''}
        <th>讀過別人後修正</th><th>輸入 tokens</th><th>輸出 tokens</th><th>秒</th></tr></thead>
        <tbody>
          ${live.map((t) => html`<tr>
            <td><b>${t.label}</b></td><td>${t.name}${t.lead ? html` <span class="chip cloud">寫建議</span>` : ''}</td>
            <td class="num">${t.mean.toFixed(1)}</td><td class="num">${t.lo}–${t.hi}</td>
            ${several ? html`<td class="num">${rank(t.peers.rank)}</td><td class="num">${gap(t.peers.gap)}</td><td class="num">${signed(t.peers.bias.overall)}</td>` : ''}
            <td class="num">${t.moved.toFixed(1)} 分</td><td class="num">${n0(t.tokens_in)}</td><td class="num">${n0(t.tokens_out)}</td><td class="num">${Math.round(t.seconds)}</td></tr>`)}
          <tr class="local-row"><td><b>地端</b></td><td>${s.local.model} <span class="chip local">在這台電腦上</span></td>
            <td class="num">${s.local.mean.toFixed(1)}</td><td class="num">${s.local.lo}–${s.local.hi}</td>
            ${several ? html`<td class="num">${rank(s.r1.rank)}</td><td class="num">${gap(s.r1.gap)}</td><td class="num">${signed(s.r1.bias.overall)}</td>` : ''}
            <td class="num">${s.local.moved.toFixed(1)} 分</td><td class="num muted">0</td><td class="num muted">0</td><td></td></tr>
        </tbody></table></div>
      ${!several && html`<p class="small">地端模型獨自評分時，和這位評審的排序一致度 <b>${rank(s.r1.rank)}</b>、平均分差 <b>${gap(s.r1.gap)}</b>；
        讀過評審的評語後是 ${rank(s.r2.rank)}、${gap(s.r2.gap)}。</p>`}
      ${dropped.map((t) => html`<div class="note bad">${t.name} 沒有完成，這場沒有算它：${t.error}</div>`)}
    </div>

    <div class="card stack review">
      <h2>${(s.teachers.find((t) => t.lead) || {}).name || '評審'} 給地端模型的建議</h2>
      <div class="headline">${s.advice.summary}</div>
      ${s.advice.did_well.length > 0 && html`<div><h3>做得好、要保持的</h3><ul class="plain">${s.advice.did_well.map((x) => html`<li>${x}</li>`)}</ul></div>`}
      ${s.advice.habits.length > 0 && html`<div><h3>反覆出現的毛病</h3>
        <ol class="problems">${s.advice.habits.map((h) => html`<li><b>${h.pattern}</b>
          <p class="muted">${h.evidence}</p><p><span class="chip local">改成</span>　${h.correction}</p></li>`)}</ol></div>`}
      ${s.advice.rules.length > 0 && html`<div><h3>評審建議的原則</h3><ol class="rules">${s.advice.rules.map(asRule).map((r) => html`<li><${RuleText} r=${r} /></li>`)}</ol></div>`}
      ${s.advice.copying && html`<p class="small muted">第二輪是思考過還是照抄：${s.advice.copying}</p>`}
    </div>

    <div class="card stack">
      <h2>地端模型讀完之後</h2>
      ${s.written_by === 'local'
        ? html`${s.reflection && html`<p>「${s.reflection}」</p>`}`
        : html`<div class="note">地端模型這次沒有寫出可用的筆記，所以直接記下了評審建議的原則。</div>`}
      <p class="small muted">這場在筆記裡新增了 ${added.length} 條${revised.length ? `、改寫了 ${revised.length} 條` : ''}；原有的 ${before.length - revised.length} 條沒有動。</p>
      ${added.length > 0 && html`<ol class="rules">${added.map((r) => html`<li><${RuleText} r=${r} /> <span class="chip local">新</span></li>`)}</ol>`}
      ${revised.map((r) => html`<p class="small"><span class="muted">改寫：</span><s class="faint">${r.before}</s>　→　${r.after}</p>`)}
      ${s.first_try && html`<div class="note">${`第一次複習時，它帶著剛加的原則評得${s.first_try.retest.after.bias.overall > 0 ? '偏高' : '偏低'} ${Math.abs(s.first_try.retest.after.bias.overall).toFixed(1)} 分、`
        + `排序一致度 ${rank(s.first_try.retest.before.rank)} → ${rank(s.first_try.retest.after.rank)}，所以程式把這個結果告訴它，請它自己把那幾條改得有界線一點。上面是改過的版本，原本寫的是：`}
        <ul class="plain small">${s.first_try.added.map((r) => html`<li>${r.text}</li>`)}</ul></div>`}
      ${rt && html`<div class="note ${rt.verdict === 'worse' ? 'bad' : 'local'}">
        <b>複習：帶著新筆記獨自重評同一批照片，${VERDICT[rt.verdict][0]}。</b>
        和評審團第二輪的結論相比，排序一致度 ${rank(rt.before.rank)} → ${rank(rt.after.rank)}，平均分差 ${gap(rt.before.gap)} → ${gap(rt.after.gap)}${
          rt.after.bias && Math.abs(rt.after.bias.overall) >= 0.5 ? `，整體分數平均${rt.after.bias.overall > 0 ? '偏高' : '偏低'} ${Math.abs(rt.after.bias.overall).toFixed(1)} 分` : ''}。
        <span class="muted">這批照片它才剛討論過，所以這只能看出筆記有沒有把它帶往對的方向；真正的考試是下一場研習的獨自評分。</span></div>`}
      ${!rt && html`<p class="small faint">這場沒有完成複習（地端模型中途沒有回應），所以新筆記直接採用了。</p>`}
      ${!s.adopted && html`<div class="note bad"><b>這一場新增的筆記沒有採用。</b>
        ${s.first_try ? '它自己修正過一次之後，' : ''}帶著它重評還是離評審團更遠，所以地端模型繼續用這場之前的筆記；這一場的版本留在上方筆記的「其他版本」裡。
        ${canAdopt ? html`<div style="margin-top:8px"><button class="btn sm" onClick=${() => use(s.knowledge_after, '已採用這一場新增的筆記。')}>還是採用</button></div>` : ''}</div>`}
      ${s.adopted && inUse && html`<div><button class="btn ghost sm" onClick=${() => use(s.knowledge_before, '已回到這場研習之前的筆記。')}>不要這一場新增的，回到之前的筆記</button></div>`}
    </div>

    <div class="card stack">
      <h2>逐張紀錄</h2>
      <p class="small muted">每張照片六個面向的分數。「評審團」是所有評審的平均。點開看每一位寫了什麼、第二輪改了什麼。</p>
      ${s.photo_ids.map((pid, i) => html`<${PhotoRecord} key=${pid} s=${s} pid=${pid} no=${i + 1} live=${live} onOpen=${() => setView({ ids: s.photo_ids, index: i })} />`)}
    </div>
    ${view && html`<${PhotoViewer} ids=${view.ids} index=${view.index} onClose=${() => setView(null)} />`}
  </div>`;
}

function PhotoRecord({ s, pid, no, live, onOpen }) {
  const p = s.photos[pid];
  if (!p) return null;
  const num = (v) => (v == null ? '' : Number.isInteger(v) ? v : v.toFixed(1));
  const row = (label, e, cls) => e && html`<tr class=${cls || ''}><td>${label}</td>${s.dims.map(([k]) => html`<td class="num">${num(e[k] ?? (e.scores ? e.scores[k] : null))}</td>`)}</tr>`;
  const said = (who, e, cls) => e && html`<div class="said ${cls || ''}"><b>${who}</b>
    <span>優點：${e.strengths}</span><span>缺點：${e.weaknesses}</span><span>改進：${e.improve}</span>
    ${e.stance ? html`<span class="muted">${e.stance}。${e.changed}</span>` : ''}</div>`;
  return html`<details class="record"><summary>
      <img loading="lazy" src=${thumb(pid)} alt="" onClick=${(e) => { e.preventDefault(); onOpen(); }} />
      <span class="grow"><b>照片 ${no}</b>
        <span class="chip local" style="margin-left:12px">地端 ${p.local1.scores.overall} → ${p.local2.scores.overall}${p.local3 ? ` → ${p.local3.scores.overall}` : ''}</span>
        <span class="chip cloud" style="margin-left:6px">評審團 ${p.panel1.overall.toFixed(1)} → ${p.panel2.overall.toFixed(1)}</span></span>
      <span class="small faint">整體分數：第一輪 → 第二輪${p.local3 ? ' → 複習' : ''}</span></summary>
    <div class="scroll-x"><table class="scores"><thead><tr><th></th>${s.dims.map(([, zh]) => html`<th>${zh}</th>`)}</tr></thead><tbody>
      ${row('地端：第一輪（獨自）', p.local1, 'local-row')}
      ${row('評審團：第一輪', p.panel1)}
      ${row('地端：第二輪', p.local2, 'local-row')}
      ${row('評審團：第二輪', p.panel2)}
      ${row('地端：複習（帶新筆記）', p.local3, 'local-row')}
    </tbody></table></div>
    <div class="saids">
      ${said('地端，第一輪', p.local1, 'local')}
      ${live.map((t) => said(`${t.label}，第一輪`, (p.t[t.i] || {}).r1))}
      ${said('地端，第二輪', p.local2, 'local')}
      ${live.map((t) => said(`${t.label}，第二輪`, (p.t[t.i] || {}).r2))}
      ${said('地端，複習', p.local3, 'local')}
    </div>
  </details>`;
}
