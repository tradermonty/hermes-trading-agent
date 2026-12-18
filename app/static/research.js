// Keep research state outside #chatLog, which is replaced on every chat poll.
window.RallyDesk = (() => {
  "use strict";
  const open = $("#rallyOpen");
  if (!open) return; // CHAT=0
  const pane = $("#research"), status = $("#rallyStatus"), form = $("#rallyForm");
  const results = $("#rallyResults"), history = $("#rallyHistory");
  const tr = (ja, en) => LANG === "en" ? en : ja;
  const narrow = matchMedia("(max-width:859px)");
  let active = false, generation = 0, timer, reference, current, pendingKey;
  const pins = new Map();

  // Keep the selected context visible and removable even after switching to mobile chat.
  function attach(ref) {
    reference = ref;
    $("#rallyRef").hidden = !ref;
    if (!ref) return;
    const label = "#" + ref.id + " · " + ref.variants.join(" / ");
    $("#rallyShow").textContent = tr("参照中 ", "Using ") + label;
    $("#rallyShow").title = "Failed Rally " + label;
    $("#rallyDetach").setAttribute("aria-label", tr("検証結果を相談から外す", "Detach backtest results"));
  }
  $("#rallyShow").onclick = () => display(true);
  $("#rallyDetach").onclick = () => attach(null);

  function message(code) {
    const errors = {
      skill_missing: tr("スキルが未導入です。app/update_skills.sh で更新してください。", "Install or refresh skills with app/update_skills.sh."),
      fmp_missing: tr("FMP_API_KEY が未設定です。", "FMP_API_KEY is missing."),
      csv_missing: tr("サーバーに価格CSVがありません。", "The price CSV is missing on the server."),
      invalid_range: tr("確定済みの2営業日以上を指定してください。", "Select at least two completed sessions."),
      invalid_plan: tr("検証条件を確認してください。", "Check dates, source and costs."),
      screen_failed: tr("検出に失敗しました。FMPの利用権限、CSVの対象日、SPYの欠損、依存パッケージを確認してください。",
        "Screen failed. Check FMP access, CSV dates, missing SPY sessions and skill dependencies."),
      coverage: tr("開始前140営業日と期間末までのSPY価格が必要です。", "Include 140 prior SPY sessions and prices through the end."),
      invalid_output: tr("入力または検出結果を検証できませんでした。", "Input or scanner output did not validate."),
      timeout: tr("検出が時間上限に達しました。", "The scanner timed out."),
      queue_full: tr("受付済みが3件あります。完了後に再試行してください。", "Three batches pending. Retry after one finishes."),
      interrupted: tr("再起動により中断しました。", "Interrupted by restart."),
      cancelled: tr("停止しました。", "Cancelled."),
      Conflict: tr("状態が変わりました。履歴から最新の結果を開いてください。", "State changed. Reopen from history.")
    };
    return Object.hasOwn(errors, code) ? errors[code] : tr("読み込みに失敗しました。再試行してください。", "Could not load. Try again.");
  }

  function navigate(tab) {
    document.body.classList.toggle("research", active && tab === "chat");
  }
  function display(show) {
    active = show;
    pane.hidden = !show;
    navigate($("#chat").classList.contains("on") ? "chat" : "");
    open.setAttribute("aria-expanded", String(show));
    if (show) {
      $("#rallyBack").textContent = tr("相談に戻る", "Back to chat");
      $("#rallyNew").textContent = tr("新しい検証", "New test");
      history.setAttribute("aria-label", tr("検証履歴", "Batch history"));
    }
  }
  function card(m) {
    if (m.role !== "agent" || m.origin !== "rally" || !Number.isSafeInteger(m.rally_id)) return "";
    const label = m.rally_id ? tr("進捗・結果を開く", "View progress and results") : tr("検証条件を開く", "Review plan");
    return `<button class="rally-link" data-batch="${m.rally_id}">${label} →</button>`;
  }
  function stateLabel(b) {
    const labels = tr({queued:"待機中",running:"実行中",done:"完了",partial:"一部完了",failed:"失敗",cancelled:"停止"},
      {queued:"Queued",running:"Running",done:"Done",partial:"Partial",failed:"Failed",cancelled:"Stopped"});
    return typeof b.state === "string" && Object.hasOwn(labels, b.state) ? labels[b.state] : "";
  }
  function validId(id) {
    return Number.isSafeInteger(id) && id > 0;
  }
  function validBatch(b) {
    return validId(b?.id) && !!stateLabel(b) && ["CSV", "FMP"].includes(b.source)
      && [b.start, b.end].every(d => typeof d === "string" && /^\d{4}-\d{2}-\d{2}$/.test(d))
      && Number.isInteger(b.completed) && b.completed >= 0 && b.completed <= 10;
  }
  function validResults(b) {
    // Charts also read these arrays asynchronously in a ResizeObserver.
    if (!Array.isArray(b.variants) || b.variants.some(v => !v?.id)) return false;
    const runs = b.variants.filter(v => !v.error);
    if (runs.length !== b.completed || (b.state === "done" && b.completed !== 10)) return false;
    return runs.every(v => v.metrics && Array.isArray(v.trades) && Array.isArray(v.dates)
      && v.dates.length > 0 && [v.nav, v.dd].every(a => Array.isArray(a) && a.length === v.dates.length));
  }
  function option(b) {
    return new Option(`#${b.id} · ${b.start} – ${b.end} · ${b.source} · ${stateLabel(b)}`, b.id);
  }
  async function refresh(seq, id) {
    const d = await api("/api/rally", {cache:"no-store"});
    if (generation !== seq) return;
    if (!Array.isArray(d?.batches) || !d.available) throw new Error("invalid_history");
    const batches = d.batches.filter(validBatch);
    history.replaceChildren(new Option(tr("検証履歴", "Batch history"), ""), ...batches.map(option));
    history.hidden = !id && !batches.length;
    history.value = String(id || "");
    return d.available;
  }
  function reset(id) {
    clearTimeout(timer);
    generation++;
    current = id;
    attach(null);
    display(true);
    $("#rallyScroll").scrollTop = 0;
    form.replaceChildren();
    results.replaceChildren();
    status.textContent = tr("読み込み中…", "Loading…");
    return generation;
  }
  async function plan() {
    const seq = reset(null);
    let a;
    try { a = await refresh(seq); }
    catch (e) { if (seq === generation) status.textContent = message(e.message); return; }
    if (!a) return;
    const disabled = !a.ready || !(a.csv || a.fmp);
    const begin = a.latest ? Math.max(2012, Number(a.latest.slice(0,4)) - 5) + "-01-01" : "";
    const start = a.earliest > begin ? a.earliest : begin;
    const csv = tr("ローカルCSV", "Local CSV");
    const hint = tr("CSVはアプリのデータフォルダの failed-rally-prices.csv。SPYを含め、開始前140営業日以上の調整済みOHLCが必要です。",
      "CSV uses failed-rally-prices.csv in the app data folder. Include SPY, adjusted OHLC and 140 warm-up sessions.");
    status.textContent = "";
    form.innerHTML = `<form class="card" id="rallyPlan">
      <h2>${tr("反発失敗後の下落を検証", "Test for declines after a failed rebound")}</h2>
      ${a.ready ? `<p>${tr("対象はスキル付属の固定リスト", "Fixed skill universe · ")}${esc(a.requested)}${tr("銘柄。データ不足の銘柄は除外します。", " symbols. Incomplete histories may be excluded.")}</p>` : ""}
      <p>${tr("日足・週足 × 3、5、10、15、20営業日保有の10案。確定後の次の寄りで売り、指定日数後の寄りで清算します。",
        "Daily and weekly signals × 3, 5, 10, 15 and 20 sessions. Simulated shorts enter at the next open after release and exit at the open after the holding period.")}</p>
      <div class="rally-fields">
        <label>${tr("開始日", "From")}<input name="start" type="date" required min="${esc(a.earliest)}" max="${esc(a.latest)}" value="${esc(start)}"></label>
        <label>${tr("終了日", "Through")}<input name="end" type="date" required min="${esc(a.earliest)}" max="${esc(a.latest)}" value="${esc(a.latest)}"></label>
        <label>${tr("片道コスト (bp)", "Cost per side (bp)")}<input name="cost_bps" type="number" required min="0" max="500" step="any" value="5"></label>
        <label>${tr("年率貸株料 (%)", "Annual borrow (%)")}<input name="borrow_pct" type="number" required min="0" max="100" step="any" value="3"></label>
      </div>
      <label>${tr("価格データ", "Prices")}<select name="source">
        <option value="FMP" ${a.fmp ? "" : "disabled"}>FMP · ${tr("配当調整済み", "dividend adjusted")}</option>
        <option value="CSV" ${a.csv ? "selected" : "disabled"}>${csv}</option></select></label>
      <p class="rally-hint"></p>
      <p class="rally-warning">${tr("初期資金10万ドル、1銘柄に前日純資産の10%、同時8銘柄まで。期末は終値清算。貸株可否・追証は未考慮。表示した条件のみで検証し、発注は行いません。",
        "$100k initial cash, 10% of prior NAV per position, up to 8 names. Liquidate at the last close. No borrow availability or margin checks. Only the displayed rules apply. No orders.")}</p>
      <p role="alert" id="rallyError"></p>
      <button class="btn" id="rallyStart" ${disabled ? "disabled" : ""}>${tr("10案を一括検証", "Run 10 backtests")}</button>
    </form>`;
    const el = $("#rallyPlan");
    function update() {
      pendingKey = null;
      $(".rally-hint").textContent = el.elements.source.value === "FMP"
        ? tr("FMPのAPIを使用します。取得は10案で共通です。", "Uses FMP API requests. Prices are fetched once per batch.")
        : hint;
    }
    el.oninput = update;
    update();
    if (disabled) $("#rallyError").textContent = !a.ready ? message("skill_missing")
      : message("fmp_missing") + " " + message("csv_missing");
    el.onsubmit = async e => {
      e.preventDefault();
      const startBtn = $("#rallyStart");
      if (startBtn.disabled) return;
      startBtn.disabled = true;
      const spec = Object.fromEntries(new FormData(el));
      spec.cost_bps = Number(spec.cost_bps);
      spec.borrow_pct = Number(spec.borrow_pct);
      pendingKey ||= Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2,"0")).join("");
      try {
        const d = await api("/api/rally", {method:"POST",body:JSON.stringify({...spec,request_id:pendingKey})});
        if (!validId(d?.id)) throw new Error("invalid_receipt");
        if (generation === seq) view(d.id);
        pollChat();
      } catch (err) {
        if (generation === seq) {
          $("#rallyError").textContent = message(err.message);
          startBtn.disabled = false;
        }
      }
    };
  }

  async function ask(text, variants) {
    const ref = {id:current, variants};
    attach(ref);
    if (narrow.matches) display(false);
    try {
      await api("/api/chat", {method:"POST",body:JSON.stringify({text,rally:ref})});
      pollChat();
      scrollTo(0, document.body.scrollHeight);
    } catch (err) { alert(message(err.message)); }
  }

  function view(id) {
    if (!validId(id)) return;
    const seq = reset(id);
    // The list and detail requests race. A late list must not roll back a detail
    // label, and a broken detail must not overwrite a good list entry.
    let detailLabel;
    function selectBatch() {
      if (seq !== generation) return;
      const opt = Array.from(history.options).find(o => o.value === String(id));
      if (!opt) history.add(new Option(detailLabel || "#" + id, id));
      else if (detailLabel) opt.text = detailLabel;
      history.hidden = false;
      history.value = String(id);
    }
    refresh(seq, id).then(selectBatch, selectBatch);
    async function check() {
      try {
        const b = await api("/api/rally/" + id, {cache:"no-store"});
        if (seq !== generation) return;
        if (!validBatch(b) || b.id !== id) throw new Error("invalid_batch");
        const live = b.state === "running" || b.state === "queued";
        if (!live && !validResults(b)) throw new Error("invalid_batch");
        const count = `#${id} · ${stateLabel(b)} · ${b.completed}/10`;
        status.textContent = b.state === "done" ? "" : count + (b.error ? " · " + message(b.error) : "");
        detailLabel = option(b).text;
        selectBatch();
        if (live) {
          const stop = document.createElement("button");
          stop.textContent = tr("停止", "Stop");
          stop.onclick = async () => {
            stop.disabled = true;
            try { await api("/api/rally/" + id + "/cancel", {method:"POST",body:"{}"}); }
            catch (err) { if (seq === generation) status.textContent = message(err.message); }
          };
          status.append(" ", stop);
          timer = setTimeout(check, 1800);
        } else {
          if (b.variants?.length) RallyResults.mount(results, b, {
            english: LANG === "en", ids:pins.get(id), onAsk:ask,
            onSelect(ids) {
              pins.set(id, ids);
              attach(ids.length ? {id,variants:ids} : null);
            }
          });
          pollChat();
        }
      } catch (err) {
        if (seq !== generation) return;
        const reason = err.message === "invalid_json" ? tr("応答を読み取れませんでした。", "Unreadable response.")
          : err.message === "invalid_batch" ? tr("検証データを確認できませんでした。", "Invalid batch data.")
          : tr("結果を読み込めませんでした。", "Could not load results.");
        status.textContent = "#" + id + " · " + reason + " ";
        const retry = document.createElement("button");
        retry.textContent = tr("結果を再取得", "Retry loading results");
        retry.title = tr("検証は再実行しません", "This does not rerun the backtest");
        retry.onclick = () => {
          retry.disabled = true;
          status.textContent = "#" + id + tr(" · 再読み込み中…", " · Reloading…");
          check();
        };
        status.append(retry);
      }
    }
    check();
  }

  const bar = $("#rallyDivider");
  function resize(x) {
    const width = Math.max(335, Math.min(innerWidth - 500, x));
    document.body.style.setProperty("--chat-width", width + "px");
  }
  bar.onpointerdown = e => bar.setPointerCapture(e.pointerId);
  bar.onpointermove = e => { if (bar.hasPointerCapture(e.pointerId)) resize(e.clientX); };
  bar.onkeydown = e => {
    if (!["ArrowLeft","ArrowRight"].includes(e.key)) return;
    e.preventDefault();
    resize(bar.getBoundingClientRect().left + (e.key === "ArrowLeft" ? -24 : 24));
  };
  new ResizeObserver(() => document.body.style.setProperty("--head-height",
    $("header").getBoundingClientRect().height + "px")).observe($("header"));
  history.onchange = () => { if (history.value) view(Number(history.value)); else plan(); };
  $("#rallyNew").onclick = plan;
  $("#rallyBack").onclick = () => display(false);
  $("#chatLog").addEventListener("click", e => {
    const btn = e.target.closest("[data-batch]");
    if (btn) Number(btn.dataset.batch) ? view(Number(btn.dataset.batch)) : plan();
  });
  open.hidden = false;
  open.onclick = () => {
    if (!active && (current || form.childElementCount)) display(true);
    else plan();
  };
  return {navigate,card,plan,selection:() => reference || undefined};
})();
