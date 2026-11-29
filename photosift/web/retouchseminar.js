// The retouching seminar: every model edits the same photos, the versions are judged blind against the
// untouched photo, and the on-device model keeps a retouching notebook. Any version can be adopted.
import { html, useState, useEffect, useCallback, api, fail, toast, useApp, Icon, thumb, n0 } from './ui.js';
import { Notebook, PhotoPicker, RuleText, asRule, when } from './seminar.js';

const VERDICT = { better: ['更接近最高分的版本', 'good'], worse: ['離最高分的版本更遠', 'bad'], same: ['差不多', ''] };
const signed = (v) => (v == null ? '—' : (v > 0 ? '+' : '') + v.toFixed(1));
const gainClass = (v) => (v > 0.05 ? 'good' : v < -0.05 ? 'bad' : '');
const render = (pid, recipe) => `/api/edit/${pid}/render?px=1024&r=${encodeURIComponent(JSON.stringify(recipe || {}))}`;

export function RetouchSeminar() {
  const { status, jobTick, running, startJob, go } = useApp();
  const [o, setO] = useState(null);
  const [n, setN] = useState(6);
  const [open, setOpen] = useState(null);
  const [chosen, setChosen] = useState(null);
  const [picking, setPicking] = useState(false);
  const load = useCallback(() => api(`/retouch-seminar?n=${n}${chosen ? `&ids=${chosen.join(',')}` : ''}`).then(setO).catch(fail), [n, chosen]);
  useEffect(() => { load(); }, [jobTick, n, chosen]);
  useEffect(() => { setOpen(null); setChosen(null); }, [jobTick]);
  useEffect(() => {
    const again = () => { if (!document.hidden) load(); };
    window.addEventListener('focus', again);
    return () => window.removeEventListener('focus', again);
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
      <h2>讓地端模型跟外部模型一起修你的照片</h2>
      <p class="muted">${'每一場後製研習：地端模型和每一位外部評審各自替同一批照片決定後製；接著把所有版本連同沒有動過的原圖混在一起，不標示是誰修的，請評審打分數，'
        + '所以「後製有沒有讓照片變好」是量出來的，不後製也可能是最好的版本。然後評審看地端模型的修法和分數結果，寫一份後製建議；地端模型讀完，把學到的寫進後製筆記。'
        + '每個版本都會留下來，你可以把喜歡的那個採用成那張照片的後製。'}</p>
      <${Notebook} o=${o} reload=${load} kind="retouch" />
    </div>

    <div class="card stack">
      <h2>開一場後製研習</h2>
      ${chosen
        ? html`<div class="row wrap"><span class="muted">這次修你自己選的 ${out.photo_ids.length} 張</span>
            <button class="btn sm" onClick=${() => setPicking(true)}>重新選</button>
            <a class="small" onClick=${() => setChosen(null)}>改回自動挑選</a></div>`
        : html`<div class="row wrap"><span class="muted">這次修</span>
            <div class="seg">${[4, 6, 8].map((k) => html`<button class=${n === k ? 'on' : ''} onClick=${() => setN(k)}>${k} 張</button>`)}</div>
            <button class="btn sm" onClick=${() => setPicking(true)}>自己選照片</button>
            <a class="small" onClick=${load}>重新整理</a></div>`}
      ${out.photo_ids.length > 0 && html`<div class="minis marked">${out.photo_ids.map((pid) => html`<span key=${pid}>
        <img loading="lazy" src=${thumb(pid, true)} alt="" />
        ${out.studied[pid] ? html`<i>修過 ${out.studied[pid]} 次</i>` : html`<i class="new">新</i>`}</span>`)}</div>`}
      ${!chosen && html`<p class="small muted">${o.picks < 2 ? '自動挑選用的是你在圖庫按 P 挑選的照片，目前不到兩張。可以到圖庫多挑幾張，或按「自己選照片」從整個相片庫選。'
        : out.fresh === out.photo_ids.length ? '優先取還沒在後製研習裡修過、你也還沒自己修過的照片。研習一律從原圖開始修，不會動到你已經做的後製。'
        : `你挑選的照片裡只剩 ${out.fresh} 張沒在後製研習裡修過，其餘是修過最少次的。可以到圖庫多挑幾張，或按「自己選照片」。`}</p>`}
      <div>
        <h3>評審團</h3>
        <table><tbody>${out.teachers.map((t) => html`<tr>
          <td style="width:70px"><b>${t.label}</b></td><td>${t.name}${t.lead ? html` <span class="chip cloud">負責寫建議</span>` : ''}
            ${!t.ready ? html` <span class="chip bad">${t.access === 'api' ? '還沒有設定 API key' : '找不到這個命令列工具'}</span>` : ''}</td>
          <td class="num muted" style="white-space:nowrap">${enough && t.ready ? `約 ${n0(t.est_tokens)} tokens` : ''}</td></tr>`)}</tbody></table>
        <p class="small muted" style="margin-top:8px">每多一位評審，每張照片就多一個版本要評，所以這種研習的花費隨評審人數增加得比較快。
          <a onClick=${() => go('settings')}>到設定調整評審團</a></p>
      </div>
      <div class="row wrap">
        <button class="btn primary" disabled=${running || !ready || !local.ok} title=${local.ok ? '' : local.error}
          onClick=${() => startJob('/retouch-seminar/run', { photo_ids: out.photo_ids, n })}><${Icon} name="cloud" size=${14} /> 開始後製研習</button>
        ${!enough && html`<span class="small faint">至少要兩張照片。</span>`}
        ${enough && !reachable && html`<span class="small faint">評審團裡沒有一位可以連上，請先到設定填入 API key 或安裝命令列工具。</span>`}
        ${ready && html`<span class="small muted">每位評審會先收到這 ${out.photo_ids.length} 張原圖（${out.image_px}px），再收到所有版本的縮圖（${out.eval_px}px）來盲評。
          合計約 ${n0(out.est_tokens)} tokens（不含模型思考用掉的）。</span>`}
        ${!local.ok && html`<span class="small faint">地端模型還沒連上，研習需要它。</span>`}
      </div>
    </div>

    ${o.sessions.length > 0 && html`<div class="card stack">
      <h2>進步紀錄</h2>
      <p class="small muted">「地端後製的效果」是評審盲評時，地端模型修的版本平均比原圖高或低幾分。它每一場都是帶著當時的後製筆記修的，所以這一欄就是筆記的成績單。照片每場不同，要看幾場下來的趨勢。</p>
      <div class="scroll-x"><table class="history"><thead><tr><th>場次</th><th>照片</th><th>評審團</th><th>當時的筆記</th><th>地端後製的效果</th><th>變好／變差</th>
        <th>評審後製的效果</th><th>不後製最好</th><th>複習</th><th>tokens</th><th></th></tr></thead>
        <tbody>${o.sessions.map((s, i) => html`<tr class=${shown === s.id ? 'sel' : ''}>
          <td>第 ${i + 1} 場　<span class="muted">${when(s.created_at)}</span></td><td class="num">${s.photos}</td>
          <td class="small">${s.teachers.map((t) => t.name).join('、')}</td><td class="num">${s.had_rules ? `${s.had_rules} 條` : '還沒有'}</td>
          <td class="num"><span class="chip ${gainClass(s.summary.local_gain)}">${signed(s.summary.local_gain)} 分</span></td>
          <td class="num">${s.summary.local_better}／${s.summary.local_worse}</td>
          <td class="num">${s.teachers.map((t) => signed(t.gain)).join('、')}</td>
          <td class="num">${s.summary.untouched_best} 張</td>
          <td>${s.retest ? html`<span class="chip ${VERDICT[s.retest.verdict][1]}">${VERDICT[s.retest.verdict][0]}</span>` : html`<span class="faint">—</span>`}
            ${!s.adopted ? html` <span class="small faint">筆記未採用</span>` : ''}</td>
          <td class="num">${n0(s.tokens)}</td>
          <td><a onClick=${() => setOpen(s.id)}>${shown === s.id ? '顯示中' : '看紀錄'}</a></td></tr>`)}</tbody></table></div>
    </div>`}

    ${picking && html`<${PhotoPicker} base="/retouch-seminar" max=${o.max_photos} start=${out.photo_ids} onClose=${() => setPicking(false)}
      onDone=${(ids) => { setChosen(ids); setPicking(false); }} />`}
    ${shown && html`<${Session} key=${shown + ':' + jobTick} sid=${shown} index=${o.sessions.findIndex((s) => s.id === shown) + 1}
      activeId=${o.knowledge.id} reload=${load} />`}
  </div>`;
}

function Session({ sid, index, activeId, reload }) {
  const [s, setS] = useState(null);
  useEffect(() => { api('/retouch-seminar/' + sid).then(setS).catch(fail); }, [sid]);
  if (!s) return null;
  const sm = s.summary;
  const live = s.teachers.filter((t) => !t.error);
  const dropped = s.teachers.filter((t) => t.error);
  const added = (s.added || []).map(asRule);
  const revised = s.revised || [];
  const rt = s.retest;
  const adopt = async (pid, key, msg) => {
    try { setS(await api(`/retouch-seminar/${sid}/adopt`, { body: { photo_id: pid, version: key } })); toast(msg); } catch (e) { fail(e); }
  };
  const use = async (kid, msg) => {
    try { await api(`/seminar/knowledge/${kid || 0}/restore?kind=retouch`, { method: 'POST' }); reload(); toast(msg); } catch (e) { fail(e); }
  };
  const inUse = activeId === s.knowledge_after;
  const canAdopt = !inUse && (activeId || null) === (s.knowledge_before || null);

  return html`<div class="stack" style="gap:18px">
    <div class="card stack">
      <h2>第 ${index} 場的結果</h2>
      <div class="tiles">
        <div class="tile"><span class="l">地端模型的後製</span><b class="v num">${signed(sm.local_gain)} 分</b>
          <span class="s">和原圖相比，${sm.local_n} 張裡 ${sm.local_better} 張變好、${sm.local_worse} 張變差</span></div>
        ${live.map((t) => html`<div class="tile"><span class="l">${t.label}的後製</span><b class="v num">${signed(t.gain)} 分</b>
          <span class="s">${t.name}；${t.best} 張拿到最高分</span></div>`)}
        <div class="tile"><span class="l">不後製就是最好的</span><b class="v num">${sm.untouched_best} 張</b><span class="s">修圖要克制：這幾張怎麼修都沒有比原圖好</span></div>
        <div class="tile"><span class="l">地端模型看得出哪個版本最好</span><b class="v num">${sm.judged_alike}／${sm.judged_n}</b>
          <span class="s">它自己評分時選的最佳版本，和評審一樣的張數</span></div>
        ${sm.crops && html`<div class="tile"><span class="l">有裁切的版本</span><b class="v num">${sm.crops.local + sm.crops.teachers} 個</b>
          <span class="s">${sm.crops.local + sm.crops.teachers === 0 ? '這一場沒有人裁切：邊緣沒有需要拿掉的東西，或沒有人看出來'
            : `地端 ${sm.crops.local} 張、評審 ${sm.crops.teachers} 個；${sm.crops.best} 張照片的最高分是裁切過的版本`}</span></div>`}
      </div>
      <p class="small muted">分數是評審不知道哪個版本是誰修的情況下給的整體印象（1～10 分）。差距在半分以內多半是雜訊。</p>
      ${dropped.map((t) => html`<div class="note bad">${t.name} 沒有完成，這場沒有算它：${t.error}</div>`)}
    </div>

    <div class="card stack">
      <h2>每張照片的各個版本</h2>
      <p class="small muted">想用哪個版本，按它下面的「採用」，它就會成為那張照片的後製（原始檔不會被改，之後還可以在修圖畫面繼續調整或重設）。</p>
      ${s.photo_ids.map((pid, i) => html`<${Versions} key=${pid} s=${s} pid=${pid} no=${i + 1} adopt=${adopt} />`)}
    </div>

    <div class="card stack review">
      <h2>${(s.teachers.find((t) => t.lead) || {}).name || '評審'} 給地端模型的後製建議</h2>
      <div class="headline">${s.advice.summary}</div>
      ${s.advice.did_well.length > 0 && html`<div><h3>做得好、要保持的</h3><ul class="plain">${s.advice.did_well.map((x) => html`<li>${x}</li>`)}</ul></div>`}
      ${s.advice.habits.length > 0 && html`<div><h3>反覆出現的毛病</h3>
        <ol class="problems">${s.advice.habits.map((h) => html`<li><b>${h.pattern}</b>
          <p class="muted">${h.evidence}</p><p><span class="chip local">改成</span>　${h.correction}</p></li>`)}</ol></div>`}
      ${s.advice.rules.length > 0 && html`<div><h3>評審建議的後製原則</h3><ol class="rules">${s.advice.rules.map(asRule).map((r) => html`<li><${RuleText} r=${r} /></li>`)}</ol></div>`}
    </div>

    <div class="card stack">
      <h2>地端模型讀完之後</h2>
      ${s.written_by === 'local' ? (s.reflection ? html`<p>「${s.reflection}」</p>` : '')
        : html`<div class="note">${'地端模型這次沒有寫出可用的筆記，所以直接記下了評審建議的原則。'}</div>`}
      <p class="small muted">這場在後製筆記裡新增了 ${added.length} 條${revised.length ? `、改寫了 ${revised.length} 條` : ''}。</p>
      ${added.length > 0 && html`<ol class="rules">${added.map((r) => html`<li><${RuleText} r=${r} /> <span class="chip local">新</span></li>`)}</ol>`}
      ${revised.map((r) => html`<p class="small"><span class="muted">改寫：</span><s class="faint">${r.before}</s>　→　${r.after}</p>`)}
      ${rt && html`<div class="note ${rt.verdict === 'worse' ? 'bad' : 'local'}">
        <b>複習：帶著新筆記重新決定同一批照片的後製，${VERDICT[rt.verdict][0]}。</b>
        ${`它的修法和每張照片分數最高的版本之間的距離，平均從 ${rt.before.toFixed(2)} 變成 ${rt.after.toFixed(2)}（0 代表一模一樣，數字越小越接近）。`}
        <span class="muted">這不花 token，但只是用修法的相似程度來估計；真正的成績是下一場研習的盲評。</span></div>`}
      ${!rt && html`<p class="small faint">${'這場沒有完成複習（地端模型中途沒有回應），所以新筆記直接採用了。'}</p>`}
      ${!s.adopted && html`<div class="note bad"><b>這一場新增的筆記沒有採用。</b>
        ${'帶著它重修反而離高分的版本更遠，所以地端模型繼續用這場之前的後製筆記；這一場的版本留在上方筆記的「其他版本」裡。'}
        ${canAdopt ? html`<div style="margin-top:8px"><button class="btn sm" onClick=${() => use(s.knowledge_after, '已採用這一場新增的筆記。')}>還是採用</button></div>` : ''}</div>`}
      ${s.adopted && inUse && html`<div><button class="btn ghost sm" onClick=${() => use(s.knowledge_before, '已回到這場研習之前的後製筆記。')}>不要這一場新增的，回到之前的筆記</button></div>`}
    </div>
  </div>`;
}

function Versions({ s, pid, no, adopt }) {
  const p = s.photos[pid];
  if (!p) return null;
  const applied = (s.applied || {})[pid];
  const keys = Object.keys(p.versions).filter((k) => p.scores[k] && p.scores[k].panel);
  return html`<div class="versions">
    <div class="row"><b>照片 ${no}</b>
      ${p.retest ? html`<span class="small muted">複習時它改成：${p.retest.words}</span>` : ''}</div>
    <div class="vgrid">${keys.map((k) => {
      const v = p.versions[k];
      const sc = p.scores[k];
      return html`<figure key=${k} class=${p.best === k ? 'best' : ''}>
        <img loading="lazy" src=${render(pid, v.recipe)} alt="" />
        <figcaption>
          <div class="row gap-s"><b>${k === 'orig' ? '原圖' : v.by}</b>
            <span class="num">${sc.panel.overall.toFixed(1)}</span>
            ${k !== 'orig' ? html`<span class="chip ${gainClass(v.gain)}">${signed(v.gain)}</span>` : ''}
            ${p.best === k ? html`<span class="chip cloud">評審給分最高</span>` : ''}
            ${p.local_best === k ? html`<span class="chip local" title="地端模型自己評分時，覺得這個版本最好">地端也選它</span>` : ''}</div>
          <span class="small">${k === 'orig' ? '不做任何調整' : v.unchanged ? '它認為不需要調整' : v.words}</span>
          ${v.summary ? html`<span class="small muted">${v.summary}</span>` : ''}
          <div>${applied === k ? html`<span class="chip good">已採用</span>` : v.unchanged ? ''
            : html`<button class="btn sm" onClick=${() => adopt(pid, k, k === 'orig' ? '已清除這張照片的後製，回到原圖。' : `已採用${v.by}的版本，成為這張照片的後製。`)}>${k === 'orig' ? '用原圖（清除後製）' : '採用'}</button>`}</div>
        </figcaption></figure>`;
    })}</div>
  </div>`;
}
