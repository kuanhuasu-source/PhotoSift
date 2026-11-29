// The masters collection: other photographers' work with expert commentary, found for the user's own themes,
// kept only when the user says so, and studied by the on-device model at no cost.
import { html, useState, useEffect, useCallback, api, fail, toast, useApp, Icon, n0 } from './ui.js';
import { RuleText, asRule, when } from './seminar.js';

const VERDICT = { better: ['筆記通過檢查，而且更接近評審團', 'good'], same: ['筆記通過檢查', ''], worse: ['檢查沒過，這次新增的沒有採用', 'bad'] };

export function Masters() {
  const { status, jobTick, running, startJob, go } = useApp();
  const [d, setD] = useState(null);
  const [th, setTh] = useState(null);
  const [on, setOn] = useState({});
  const [extra, setExtra] = useState('');
  const [src, setSrc] = useState({ commons: true, web: true });
  const [busy, setBusy] = useState('');
  const [out, setOut] = useState(null);
  const load = useCallback(() => api('/masters').then(setD).catch(fail), []);
  useEffect(() => { load(); }, [jobTick]);
  const local = status ? status.local : {};
  const chosen = [...((th && th.themes) || []).filter((t) => on[t.en]), ...(extra.trim() ? [{ zh: extra.trim(), en: extra.trim() }] : [])];
  useEffect(() => {
    if (!chosen.length) { setOut(null); return; }
    api('/masters/outgoing', { body: { themes: chosen, web: src.web } }).then(setOut).catch(() => setOut(null));
  }, [JSON.stringify(chosen), src.web]);
  if (!d) return null;

  const makeThemes = async (source) => {
    setBusy(source);
    try {
      const t = await api('/masters/themes', { body: { source } });
      setTh(t); setOn(Object.fromEntries(t.themes.map((x) => [x.en, true])));
      if (!t.themes.length) toast('整理不出主題。可以在下面自己輸入一個題材。', 'err');
    } catch (e) { fail(e); }
    setBusy('');
  };
  const decide = async (m, st) => {
    try { setD(await api('/masters/' + m.id, { method: 'PATCH', body: { status: st } })); } catch (e) { fail(e); }
  };
  const fresh = d.kept.filter((m) => !m.studied).length;
  const ready = chosen.length > 0 && (src.commons || src.web) && (!src.web || (out && out.ready));

  return html`<div class="stack" style="gap:18px">
    <div class="card stack">
      <h2>替地端模型準備教材：別人的好作品，和專家怎麼評它</h2>
      <p class="muted">${'依你常拍的題材，找出同類題材裡公認的好作品，連同評審或專家的評論一起收進來。地端模型之後可以自己研讀：先評一次，再對照專家的說法，把學到的寫進評審筆記，這個過程不花 token。'}</p>
      <ul class="plain small muted">
        <li><b>別人的照片是別人的。</b>${'只有授權允許保存的作品（創用 CC 或公有領域，例如維基共享資源的特色圖片）才會下載圖檔，並記下作者和授權；其他一律只存網址和評論摘要，要看圖就開原始網頁。'}</li>
        <li><b>來源要查得到。</b>${'模型上網搜尋有可能編出不存在的網頁，所以每個網址都必須出現在搜尋結果裡，程式還會實際連一次確認；找到的東西都先放在「待審」，你看過、按了收錄才算數。'}</li>
        <li><b>你的照片不會上傳。</b>${'送出去的只有題材的幾個英文關鍵字，而且是地端模型從照片描述整理出來、你看過之後才送。'}</li>
      </ul>
    </div>

    <div class="card stack">
      <h2>找作品</h2>
      <div class="row wrap"><span class="muted">第一步：整理你常拍的題材（地端模型，不花 token）</span>
        <button class="btn sm" disabled=${!!busy || !local.ok} onClick=${() => makeThemes('picks')}>${busy === 'picks' ? html`<span class="spin"></span>` : ''} 從我挑選的 ${d.picks} 張</button>
        <button class="btn sm" disabled=${!!busy || !local.ok} onClick=${() => makeThemes('all')}>${busy === 'all' ? html`<span class="spin"></span>` : ''} 從整個相片庫</button>
        ${!local.ok && html`<span class="small faint">地端模型沒有連上；可以直接在下面輸入題材。</span>`}</div>
      ${th && th.themes.length > 0 && html`<div class="row wrap gap-s">${th.themes.map((t) => html`
        <label class="theme ${on[t.en] ? 'on' : ''}"><input type="checkbox" checked=${!!on[t.en]} onChange=${(e) => setOn({ ...on, [t.en]: e.target.checked })} />
          <span><b>${t.zh}</b><span class="small muted mono">${t.en}</span></span></label>`)}</div>`}
      ${th && th.by === 'categories' && html`<p class="small faint">這些是依相片庫的分類列出的，比較籠統；照片有地端模型寫的描述時會整理得更細。</p>`}
      <div class="field" style="max-width:520px"><span>自己加一個題材（英文關鍵字搜尋效果最好）</span>
        <input type="text" value=${extra} placeholder="例如：night street photography neon" onInput=${(e) => setExtra(e.target.value)} /></div>
      <div class="stack gap-s">
        <label class="opt"><input type="checkbox" checked=${src.commons} onChange=${(e) => setSrc({ ...src, commons: e.target.checked })} />
          <span><b>維基共享資源的特色圖片</b>　<span class="small muted">自由授權，可以把圖存下來讓地端模型看著練習；附當時評審的討論。查詢本身免費。</span></span></label>
        <label class="opt"><input type="checkbox" checked=${src.web} onChange=${(e) => setSrc({ ...src, web: e.target.checked })} />
          <span><b>上網找得獎作品、專家講評與講座</b>　<span class="small muted">用 Gemini 的 Google 搜尋（API key 或 Gemini CLI，依設定頁的連線方式）。只存網址和評論摘要，不存圖。</span></span></label>
      </div>
      <div class="row wrap">
        <button class="btn primary" disabled=${running || !ready} onClick=${() => startJob('/masters/find', { themes: chosen, per_theme: 3, commons: src.commons, web: src.web })}>
          <${Icon} name="cloud" size=${14} /> 開始尋找</button>
        ${chosen.length === 0 ? html`<span class="small faint">先整理或輸入至少一個題材。</span>`
          : html`<span class="small muted">會送出去的只有這幾組字：${chosen.map((t) => html`<code style="margin-right:6px">${t.en}</code>`)}
              ${out && (out.ready || !src.web) ? `約 ${n0(out.est_tokens)} tokens` + (src.web ? `（${out.via === 'cli' ? '透過 Gemini CLI' : 'Gemini API'}${out.model ? '，' + out.model : ''}）。` : '。') : ''}
              ${src.web && out && out.via === 'cli' ? html`<span class="small faint">命令列工具每個題材要一兩分鐘，也比 API 多花很多 token。</span>` : ''}
              ${src.web && out && !out.ready ? html`<span class="chip bad">上網搜尋需要 Gemini：API key 或 Gemini CLI</span> <a onClick=${() => go('settings')}>到設定</a>` : ''}</span>`}
      </div>
    </div>

    ${d.candidates.length > 0 && html`<div class="card stack">
      <h2>待審：找到的 ${d.candidates.length} 件</h2>
      <p class="small muted">看過之後，值得當教材的按「收錄」，其餘按「不要」。不要的圖檔會刪除，同一件之後也不會再出現。</p>
      <div class="works">${d.candidates.map((m) => html`<${Work} key=${m.id} m=${m}>
        <button class="btn sm primary" onClick=${() => decide(m, 'kept')}>收錄</button>
        <button class="btn sm ghost" onClick=${() => decide(m, 'rejected')}>不要</button><//>`)}</div>
    </div>`}

    <div class="card stack">
      <div class="row"><h2 class="grow">大師照片集　${d.kept.length ? `${d.kept.length} 件` : ''}</h2>
        <button class="btn local" disabled=${running || !d.kept.length || !local.ok} title=${local.ok ? '' : local.error}
          onClick=${() => startJob('/masters/study', { n: 4 })}><${Icon} name="chip" size=${14} /> 讓地端模型研讀${fresh ? ` ${Math.min(fresh, 4)} 件新的` : '（再讀一次）'}</button></div>
      ${d.kept.length === 0 ? html`<p class="muted">還沒有收錄任何作品。</p>`
        : html`<p class="small muted">研讀不花 token：有圖的作品，地端模型會先自己評一次，再讀專家的評論；只有連結的，它讀評論摘要。學到的原則會加進評審筆記，並用上一場模型研習的照片檢查一次，變差就不採用。</p>
          <div class="works">${d.kept.map((m) => html`<${Work} key=${m.id} m=${m}>
            ${m.studied ? html`<span class="chip local">研讀過 ${m.studied} 次</span>` : html`<span class="chip">還沒研讀</span>`}
            <button class="btn sm ghost danger" onClick=${() => decide(m, 'rejected')}>移除</button><//>`)}</div>`}
    </div>

    ${d.studies.length > 0 && html`<div class="card stack">
      <h2>研讀紀錄</h2>
      ${d.studies.map((s) => html`<div class="version">
        <div class="row wrap"><b>${when(s.created_at)}</b><span class="small muted grow">${s.titles.join('、')}</span>
          ${s.check ? html`<span class="chip ${VERDICT[s.check.verdict][1]}">${VERDICT[s.check.verdict][0]}</span>` : html`<span class="chip">還沒有模型研習可以對照，直接採用</span>`}</div>
        ${s.reflection && html`<p>「${s.reflection}」</p>`}
        ${s.added.length > 0 && html`<ol class="rules">${s.added.map(asRule).map((r) => html`<li><${RuleText} r=${r} /> <span class="chip local">新</span></li>`)}</ol>`}
        ${s.check && html`<p class="small muted">${`用上一場模型研習的 ${s.check.photos} 張照片重評：排序一致度 ${s.check.before.rank ?? '—'} → ${s.check.after.rank ?? '—'}，平均分差 ${s.check.before.gap} → ${s.check.after.gap}。`}</p>`}
      </div>`)}
      <p class="small faint">筆記的內容和版本在「模型研習」分頁。</p>
    </div>`}
  </div>`;
}

function Work({ m, children }) {
  const c = m.commentary || {};
  return html`<div class="work">
    ${m.has_image ? html`<a href=${m.url} target="_blank" rel="noreferrer"><img loading="lazy" src=${`/api/masters/${m.id}/image`} alt="" /></a>`
      : html`<a class="nopic" href=${m.url} target="_blank" rel="noreferrer"><${Icon} name="frame" size=${22} /><span class="small">只存連結，圖片留在原網站</span></a>`}
    <div class="stack gap-s">
      <div><b>${m.title}</b><div class="small muted">${[m.author, m.source, m.year].filter(Boolean).join('　')}</div></div>
      <div class="row wrap gap-s">
        ${m.theme ? html`<span class="chip">${m.theme}</span>` : ''}
        ${m.license ? html`<span class="chip local" title=${m.attribution || ''}>${m.license}</span>` : ''}
        ${m.verified === true ? html`<span class="chip good">網頁確認存在</span>` : m.verified === null ? html`<span class="chip cloud" title="對方網站不讓程式讀取，或這台電腦連不上那個網站">無法自動確認，請點開看</span>` : ''}</div>
      ${c.summary ? html`<p class="small">${c.summary}</p>` : c.raw ? html`<p class="small muted">評審討論（原文）：${c.raw.slice(0, 260)}…</p>` : html`<p class="small faint">沒有找到評論。</p>`}
      ${c.quote ? html`<p class="small muted">「${c.quote}」${c.quote_by ? `　——${c.quote_by}` : ''}</p>` : ''}
      ${m.lessons.length > 0 && html`<ol class="rules small">${m.lessons.map(asRule).map((r) => html`<li><${RuleText} r=${r} /></li>`)}</ol>`}
      <div class="row wrap gap-s">${children}<a class="small" href=${m.url} target="_blank" rel="noreferrer">開啟原始頁面</a></div>
    </div>
  </div>`;
}
