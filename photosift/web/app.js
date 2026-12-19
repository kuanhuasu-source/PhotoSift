import { html, render, useState, useEffect, useRef, useCallback, api, fail, toast, Toasts, AppCtx, Icon, n0 } from './ui.js';
import { Library } from './library.js';
import { Organize } from './organize.js';
import { Contests } from './contest.js';
import { Settings } from './settings.js';
import { Mentor } from './mentor.js';
import { Exhibitions } from './exhibition.js';
import { Parties } from './party.js';
import { ToneMaster } from './tone.js';

function parseHash() {
  const [view = 'library', arg] = location.hash.replace(/^#\/?/, '').split('/');
  return { view: view || 'library', arg };
}

function jobSummary(j) {
  const r = j.result || {};
  if (j.status === 'cancelled') return '已取消，完成的部分已保留。';
  if (j.kind === 'analyze') {
    const parts = [`${n0(r.photos || 0)} 張照片`, `${r.events || 0} 個事件`, `${r.groups || 0} 組連拍或重複`];
    if (r.annotated) parts.push(`地端模型標註 ${r.annotated} 張`);
    const c = r.cleanup;
    return `分析完成：${parts.join('、')}。` + (r.annotate_error ? `（標註未執行：${r.annotate_error}）` : '')
      + (c && c.listed ? `另外找到 ${c.listed} 張可能該刪的照片（模糊、曝光、誤按、連拍裡較糊的），到「整理 → 清理」可以一次移到垃圾桶。` : '');
  }
  if (j.kind === 'cleanup_scan') return `找到 ${r.listed} 張可能該刪的照片，勾了 ${r.selected} 張` + (r.doubt ? `；${r.doubt} 張可疑的可以請地端模型看` : '') + '。';
  if (j.kind === 'cleanup_check') return `地端模型看了 ${r.checked} 張` + (r.failed ? `（${r.failed} 張失敗）` : '') + `，現在勾了 ${r.selected} 張。` + (r.left ? `還有 ${r.left} 張沒看完。` : '');
  if (j.kind === 'cleanup_trash') return `已經把 ${r.trashed} 張照片移到垃圾桶（約 ${(r.bytes / 1e6).toFixed(0)} MB），清空垃圾桶之前都可以放回原處。`
    + (r.failed.length ? `${r.failed.length} 張沒有移成功，例如 ${r.failed[0].file}：${r.failed[0].error}` : '');
  if (j.kind === 'annotate') {
    const s = r.rescored;
    return `地端模型標註了 ${r.annotated} 張` + (r.failed ? `，${r.failed} 張失敗` : '') + '。'
      + (s ? `其中 ${s.photos} 張是重新標註：平均分數 ${s.mean_before} → ${s.mean_after}，${s.up} 張升了 5 分以上、${s.down} 張降了 5 分以上。` : '')
      + (r.stale_left ? `還有 ${r.stale_left} 張的標註早於目前的筆記。` : '');
  }
  if (j.kind === 'contest_local') return `地端評審完成：${r.scored} 張` + (r.agreement != null ? `，與外部評審的一致度 ${r.agreement}` : '') + '。';
  if (j.kind === 'contest_calibrate') return `校準完成：地端與外部評審的一致度 ${r.agreement_before ?? '—'}。`;
  if (j.kind === 'contest_finals') return '決選完成。';
  if (j.kind === 'exhibit_propose') return `找到 ${r.ideas} 個可能的系列主題` + (r.named < r.ideas ? '（地端模型沒有連上，先用預設名稱）。' : '。');
  if (j.kind === 'exhibit_curate') return `策展完成：「${r.title}」，${r.works} 張作品分成 ${r.chapters} 個章節，另有 ${r.reserves} 張候補` + (r.tokens ? `，用了 ${n0(r.tokens)} tokens。` : '。');
  if (j.kind === 'exhibit_package') return `交件資料夾完成：${r.count} 張作品檔、說明牌簡報和海報${r.zip ? '，已另外打包成 zip' : ''}。原始檔沒有變動。`
    + (r.poster_text === false ? '這台電腦找不到中文字型，所以海報上只有照片、沒有文字。' : '');
  if (j.kind === 'bench') {
    if (r.cancelled) return '已取消，沒有留下評估結果。';
    const ZH = { annotate: '標註', judge: '評審', retouch: '後製建議' };
    return `評估了 ${r.models} 個模型、${r.photos} 張照片：` + Object.entries(r.picks).map(([k, v]) => `${ZH[k]}最好的是 ${v.model}`).join('，')
      + `。用了 ${n0(r.tokens)} tokens。完整的成績和建議在「大師 → 模型評估」。`;
  }
  if (j.kind === 'tone_batch') return r.cancelled ? '已取消。' : `用「${r.template}」替 ${r.proposed} 張照片列出了提案` + (r.failed ? `，${r.failed} 張失敗` : '') + '。在「調色大師」逐張或全部採用，還沒有套用到任何照片。';
  if (j.kind === 'places') {
    if (!r.groups) return r.failed ? `地端模型沒有回應，${r.failed} 組都沒有判斷。` : '沒有需要判斷地點的照片。';
    return `判斷了 ${r.groups} 組照片的地點` + (r.asked ? `，其中 ${r.asked} 組沒把握，在「整理 → 地點」等你回答` : '') + (r.failed ? `，${r.failed} 組失敗` : '')
      + '。' + (r.left ? `還有 ${r.left} 組。` : '');
  }
  if (j.kind === 'gear_guide') {
    return (r.written.length ? `寫好了 ${r.written.join('、')} 的設定教學` : '沒有寫出教學')
      + (r.tokens ? `，用了 ${n0(r.tokens)} tokens（只送文字）。` : '。') + (r.failed.length ? `${r.failed.map((f) => f.camera).join('、')} 沒有成功：${r.failed[0].error}` : '')
      + (r.written.length ? '每一項都標了把握度，不確定的請對照相機或說明書。' : '');
  }
  if (j.kind === 'party_prepare') {
    const parts = [];
    if (r.faces) parts.push(`找了 ${r.faces.scanned} 張的人臉，分出 ${r.people.new_people} 位新的人` + (r.people.joined ? `、${r.people.joined} 張臉認出是已經取名的人` : ''));
    if (r.look) parts.push(`地端模型看了 ${r.look.looked} 張` + (r.look.failed ? `（${r.look.failed} 張失敗）` : ''));
    if (r.judge) parts.push(`${r.judge.bursts} 串連拍裡，地端模型看了 ${r.judge.judged} 串` + (r.judge.failed ? `（${r.judge.failed} 串失敗）` : '') + (r.judge.left ? `，還有 ${r.judge.left} 串沒看完` : ''));
    const c = r.choose;
    if (c.bursts !== undefined) {  // a race day
      parts.push(`選了 ${c.chosen} 張：主角出現在 ${c.subject} 串裡` + (c.short ? `，其中 ${c.short} 串沒有清楚的一張` : '')
        + (c.added || c.removed ? `（和之前比，加入 ${c.added} 張、拿掉 ${c.removed} 張）` : '') + (c.held_back ? `；${c.held_back} 張因為糊掉或閉眼沒有選` : '')
        + (c.unread ? `；${c.unread} 串還沒評過` : ''));
      if (r.look_error) parts.push(`地端模型沒有回應：${r.look_error}`);
      return parts.join('。') + '。';
    }
    parts.push(`選了 ${c.chosen} 張` + (c.for_people ? `，其中 ${c.for_people} 張是為了讓每個人都有照片` : '')
      + (c.added || c.removed ? `（和之前比，加入 ${c.added} 張、拿掉 ${c.removed} 張）` : '（和之前選的一樣）')
      + (c.held_back ? `；${c.held_back} 張因為模糊或閉眼沒有選` : '') + (c.short ? `；夠好的照片不夠，少了 ${c.short} 張` : '')
      + (c.unread ? `；${c.unread} 張還沒評過，沒有選` : ''));
    return '整理好了：' + parts.join('；') + '。' + (r.look_error ? `地端模型沒有回應（${r.look_error}），先用照片品質選。` : '') + '照片沒有離開這台電腦。';
  }
  if (j.kind === 'party_package') return `分享資料夾完成：${r.count} 張照片、封面拼圖和文案，共 ${(r.bytes / 1e6).toFixed(1)} MB${r.zip ? '，另外壓好了 zip' : ''}。原始檔沒有變動。`;
  if (j.kind === 'retouch_batch') {
    if (!r.looked) return r.failed ? `地端模型沒有回應，${r.failed} 張都沒有提案。` : '沒有等著提案的照片。';
    return `地端模型看了 ${r.looked} 張：${r.proposed} 張提出後製` + (r.crops ? `（其中 ${r.crops} 張有裁切）` : '')
      + `，${r.unchanged} 張它認為不需要修` + (r.failed ? `，${r.failed} 張失敗` : '') + '。'
      + (r.proposed ? '提案在「大師 → 批次後製」等你決定，還沒有套用到任何照片。' : '') + (r.left ? `還有 ${r.left} 張等著。` : '');
  }
  if (j.kind === 'masters_find') {
    if (r.cancelled) return '已取消。';
    return `找到 ${r.found} 件，放在「待審」：${r.images} 件可以存圖、${r.links} 筆連結。`
      + (r.dropped ? `另有 ${r.dropped} 筆因為網址不在搜尋結果裡或網頁不存在而捨棄。` : '')
      + (r.unverified ? `${r.unverified} 筆的網頁無法自動確認，請自己點開看。` : '')
      + (r.tokens ? `用了 ${n0(r.tokens)} tokens。` : '沒有花 token。') + (r.notes && r.notes.length ? ` ${r.notes.join(' ')}` : '');
  }
  if (j.kind === 'masters_study') {
    if (r.cancelled) return '已取消，筆記沒有變動。';
    const head = `研讀了 ${r.works} 件作品（${r.viewed} 件有圖，它先自己評過），沒有花 token。`;
    if (r.adopted === false) return `${head}它想加 ${r.added} 條筆記，但用上一場研習的照片檢查後變差了，所以沒有採用。`;
    return `${head}評審筆記新增 ${r.added} 條，現在共 ${r.rules} 條` + (r.verdict ? '，檢查通過。' : '。');
  }
  if (j.kind === 'retouch_seminar') {
    if (r.cancelled) return '後製研習已取消，筆記沒有變動。';
    const g = (r.local_gain == null ? '' : `盲評時地端模型的後製平均讓分數 ${r.local_gain > 0 ? '+' : ''}${r.local_gain.toFixed(1)} 分（${r.local_better} 張變好、${r.local_worse} 張變差）。`)
      + (r.crops && r.crops.local + r.crops.teachers ? `有 ${r.crops.local + r.crops.teachers} 個版本裁切過。` : '');
    const note = r.adopted === false ? `它寫了 ${r.added} 條新的後製筆記，但複習時離高分的版本更遠，所以沒有採用。` : `它在後製筆記裡新增了 ${r.added} 條，現在共 ${r.rules} 條。`;
    return `後製研習完成：${r.photos} 張照片、${r.teachers} 位評審。${g}${note}用了 ${n0(r.tokens)} tokens。各個版本可以在研習頁採用。`;
  }
  if (j.kind === 'seminar') {
    if (r.cancelled) return '研習已取消，筆記沒有變動。';
    const head = `研習完成：${r.photos} 張照片、${r.teachers} 位評審` + (r.dropped ? `（另有 ${r.dropped} 位沒有完成）` : '');
    const tail = `用了 ${n0(r.tokens)} tokens。`;
    const did = `地端模型在筆記裡新增了 ${r.added ?? '幾'} 條` + (r.revised ? `、改寫了 ${r.revised} 條` : '');
    if (r.adopted === false) return `${head}。${did}，但帶著它重評反而離評審團更遠，所以這一場的沒有採用，仍用原本的筆記。${tail}`;
    const v = { better: '，複習時更接近評審團', same: '，複習時和之前差不多' }[r.verdict] || '';
    return `${head}。${did}，筆記現在共 ${r.rules} 條${v}。${tail}`;
  }
  if (j.kind === 'mentor_review') {
    if (r.mode === 'stats') return `統計完成：${n0(r.photos)} 張照片。`;
    return `講評完成：${r.headline || ''}` + (r.exercises ? `（新增了 ${r.exercises} 個練習）` : '');
  }
  if (j.kind === 'package') {
    const mb = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(2)} GB` : `${(n / 1e6).toFixed(1)} MB`);
    return r.kind === 'prelim'
      ? `初審包完成：${r.count} 件作品共 ${mb(r.bytes)}（原始檔合計 ${mb(r.original_bytes)}）。原始檔沒有變動。`
      : `完整包完成：${r.count} 件作品共 ${mb(r.bytes)}${r.zip ? '，已另外打包成 zip' : ''}。原始檔沒有變動。`;
  }
  return '完成。';
}

function JobBar({ job }) {
  if (!job || job.status !== 'running') return null;
  const pct = job.total ? Math.round((job.done / job.total) * 100) : 0;
  return html`<div class="jobbar">
    <span class="spin"></span>
    <div style="min-width:210px"><b>${job.stage || job.title}</b><div class="small muted ellipsis" style="max-width:340px">${job.message}</div></div>
    <div class="prog ${job.total ? '' : 'ind'}"><i style=${`width:${pct}%`}></i></div>
    <span class="num muted small" style="min-width:92px;text-align:right">${job.total ? `${n0(job.done)} / ${n0(job.total)}` : ''}</span>
    <button class="btn sm" onClick=${() => api('/job/cancel', { method: 'POST' }).catch(fail)}>取消</button>
  </div>`;
}

function App() {
  const [route, setRoute] = useState(parseHash());
  const [status, setStatus] = useState(null);
  const [libFilters, setLibFilters] = useState({});
  const lastJob = useRef(null);
  const [jobTick, setJobTick] = useState(0); // bumps whenever a job ends, so views reload

  const refresh = useCallback(() => api('/status').then(setStatus).catch(() => {}), []);

  useEffect(() => {
    const on = () => setRoute(parseHash());
    window.addEventListener('hashchange', on);
    refresh();
    return () => window.removeEventListener('hashchange', on);
  }, []);

  // Poll quickly while a job runs, slowly otherwise.
  const running = status && status.job && status.job.status === 'running';
  useEffect(() => {
    const t = setInterval(refresh, running ? 900 : 6000);
    return () => clearInterval(t);
  }, [running]);

  useEffect(() => {
    const j = status && status.job;
    if (!j) return;
    const prev = lastJob.current;
    if (prev && prev.id === j.id && prev.status === 'running' && j.status !== 'running') {
      if (j.status === 'error') toast(j.error, 'err');
      else toast(jobSummary(j));
      setJobTick((x) => x + 1);
    }
    lastJob.current = { id: j.id, status: j.status };
  }, [status]);

  const go = (view, arg) => { location.hash = arg != null ? `#/${view}/${arg}` : `#/${view}`; };
  const openLibrary = (filters) => { setLibFilters(filters || {}); go('library'); };
  const startJob = (path, body) => api(path, { method: 'POST', body: body || {} }).then(() => refresh()).catch(fail);

  const ctx = { status, refresh, go, openLibrary, startJob, jobTick, running };
  const nav = [['library', '圖庫', 'grid'], ['organize', '整理', 'layers'], ['contest', '比賽選片', 'trophy'], ['exhibit', '展覽', 'frame'], ['party', '聚會分享', 'people'], ['mentor', '大師', 'cap'],
    ['tone', '調色大師', 'palette'], ['settings', '設定', 'gear']];
  const s = status || {};
  const local = s.local || {};
  const cloud = s.cloud || {};

  return html`<${AppCtx.Provider} value=${ctx}>
    <div class="app">
      <aside class="side">
        <div class="brand"><${Icon} name="sift" size=${20} /><span>PhotoSift</span></div>
        ${nav.map(([v, label, icon]) => html`<button class="nav ${route.view === v ? 'on' : ''}" onClick=${() => go(v)}>
          <${Icon} name=${icon} /><span class="label">${label}</span></button>`)}
        <div class="side-sec">相片庫</div>
        <div class="funnel-mini">
          <div><span>全部照片</span><b>${n0(s.photos)}</b></div>
          <div><span>去除連拍重複後</span><b>${n0((s.photos || 0) - (s.duplicates || 0))}</b></div>
          <div><span>地端模型已標註</span><b>${n0(s.annotated)}</b></div>
          <div><span>你挑選的</span><b>${n0(s.picks)}</b></div>
        </div>
        <div class="side-sec">模型</div>
        <div class="dotline" title=${local.error || ''}>
          <i class="dot ${local.ok ? 'ok' : 'bad'}"></i><span class="ellipsis">地端 ${local.ok ? local.model : '未就緒'}</span></div>
        <div class="dotline">
          <i class="dot ${cloud.has_key ? 'ok' : 'warn'}"></i><span class="ellipsis">外部 ${cloud.label || ''}${cloud.has_key ? (cloud.via === 'cli' ? '（訂閱）' : '') : '（未設定）'}</span></div>
      </aside>
      <main>
        ${route.view === 'library' && html`<${Library} filters=${libFilters} setFilters=${setLibFilters} />`}
        ${route.view === 'organize' && html`<${Organize} tab=${route.arg || 'events'} />`}
        ${route.view === 'contest' && html`<${Contests} id=${route.arg ? +route.arg : null} />`}
        ${route.view === 'exhibit' && html`<${Exhibitions} id=${route.arg ? +route.arg : null} />`}
        ${route.view === 'party' && html`<${Parties} id=${route.arg ? +route.arg : null} />`}
        ${route.view === 'mentor' && html`<${Mentor} arg=${route.arg || 'habits'} />`}
        ${route.view === 'tone' && html`<${ToneMaster} />`}
        ${route.view === 'settings' && html`<${Settings} />`}
      </main>
      <${JobBar} job=${s.job} />
      <${Toasts} />
    </div>
  <//>`;
}

render(html`<${App} />`, document.getElementById('app'));
