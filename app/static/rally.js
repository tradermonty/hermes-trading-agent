// Completed Failed Rally batches. The server owns all fills, balances and metrics.
window.RallyResults = (() => {
  "use strict";
  const colors = ["#6ea8fe", "#7bd8cb", "#f0b35a", "#e58ac9"];
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c =>
    ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c]));
  const number = value => Number.isFinite(value) ? value.toFixed(2) : "—";
  const pct = value => Number.isFinite(value) ? number(value) + "%" : "—";
  const dollars = new Intl.NumberFormat("en-US", {style:"currency", currency:"USD"});
  const money = value => Number.isFinite(value) ? dollars.format(value) : "—";

  // Every variant runs on the same session index. Keep drawdown in percentage
  // points, including its zero baseline. Never normalize it by the first point.
  function chart(runs, width, t) {
    const dates = runs[0].dates;
    const left = 64, right = width - 9, last = dates.length - 1;
    const x = i => left + (right - left) * (last ? i / last : 0.5);
    const label = (a, b, s, align = "start") =>
      `<text x="${a}" y="${b}" text-anchor="${align}">${esc(s)}</text>`;
    let svg = `<svg role="img" aria-label="${t("資産推移とドローダウン", "Equity and drawdown")}"
      viewBox="0 0 ${width} 364" xmlns="http://www.w3.org/2000/svg" width="100%"
      fill="#bccce1" font-size="12" font-family="sans-serif">`;
    for (const [key, title, top, bottom] of [
      ["nav", t("資産推移", "Equity") + " · USD", 36, 189],
      ["dd", t("ドローダウン", "Drawdown"), 235, 332]
    ]) {
      let lo = key === "dd" ? 0 : 100000, hi = lo;
      for (const r of runs) for (const v of r[key]) {
        lo = Math.min(lo, v);
        hi = Math.max(hi, v);
      }
      if (hi === lo) lo -= 1;
      const y = v => top + (hi - v) / (hi - lo) * (bottom - top);
      svg += label(6, top - 18, title);
      for (let j = 0; j <= 2; j++) {
        const v = lo + (hi - lo) * j / 2;
        const axis = key === "dd" ? pct(v) : "$" + (v >= 1e6 ? (v / 1e6).toFixed(2) + "m" : v.toFixed(0));
        svg += label(left - 6, y(v) + 4, axis, "end");
        svg += `<path d="M${left} ${y(v)}H${right}" stroke="#2a3c55"/>`;
      }
      for (let j = runs.length - 1; j >= 0; j--) {
        const points = runs[j][key].map((v, i) => x(i).toFixed(2) + "," + y(v).toFixed(2)).join(" ");
        if (!j) svg += `<polygon points="${x(0)},${bottom} ${points} ${x(last)},${bottom}" fill="${colors[j]}" opacity=".09"/>`;
        svg += `<polyline points="${points}" fill="none" stroke="${colors[j]}" stroke-width="${j ? 1.5 : 2}" stroke-linejoin="round"/>
          <circle cx="${x(last)}" cy="${y(runs[j][key][last])}" r="3" fill="${colors[j]}"/>`;
      }
      const m = runs[0].metrics;
      if (key === "dd" && m.max_dd < 0) {
        const trough = dates.indexOf(m.trough_date);
        if (trough >= 0) svg += `<circle cx="${x(trough)}" cy="${y(m.max_dd)}" r="4" fill="#ff7b72"/>`;
      }
    }
    const intervals = Math.min(last, Math.max(1, Math.floor((right - left) / 113)));
    for (let i = 0; i <= intervals; i++) {
      const k = intervals ? Math.round(last * i / intervals) : 0;
      const align = !intervals ? "middle" : !i ? "start" : i === intervals ? "end" : "middle";
      svg += label(x(k), 357, dates[k], align);
    }
    return {svg:svg + "</svg>", x, left, right};
  }

  function interactivePlot(el, runs, t) {
    const dates = runs[0].dates, last = dates.length - 1;
    let current = last;
    // Redraw text at native size when the divider moves or the pane is reopened.
    const observer = new ResizeObserver(() => {
      if (!el.isConnected) return observer.disconnect();
      const width = el.clientWidth;
      if (width <= 74) return;
      const {svg, x, left, right} = chart(runs, width, t);
      el.innerHTML = svg + '<div class="rr-ruler" hidden></div><div class="rr-tooltip" role="status" hidden></div>';
      const tip = el.querySelector(".rr-tooltip"), ruler = el.querySelector(".rr-ruler");
      const hide = () => { tip.hidden = ruler.hidden = true; };
      function move(i) {
        current = Math.max(0, Math.min(last, i));
        ruler.style.left = x(current) + "px";
        tip.innerHTML = "<b>" + esc(dates[current]) + "</b>" + runs.map((r, j) =>
          `<div><b style="color:${colors[j]}">${esc(r.id)}</b> ${money(r.nav[current])} · ${pct(r.dd[current])}</div>`).join("");
        tip.hidden = ruler.hidden = false;
        const pos = x(current) > width / 2 ? x(current) - tip.offsetWidth - 8 : x(current) + 8;
        tip.style.left = Math.max(0, Math.min(width - tip.offsetWidth, pos)) + "px";
      }
      el.onpointerdown = el.onpointermove = e => {
        const offset = e.clientX - el.getBoundingClientRect().left - left;
        move(Math.round(last * offset / (right - left)));
      };
      el.onpointerleave = e => { if (e.pointerType === "mouse") hide(); };
      el.onblur = hide;
      el.onkeydown = e => {
        if (e.key === "Escape") hide();
        if (["ArrowLeft","ArrowRight"].includes(e.key)) {
          e.preventDefault();
          move(current + (e.key === "ArrowLeft" ? -1 : 1));
        }
      };
    });
    observer.observe(el);
  }

  function mount(element, batch, {english, onAsk, onSelect, ids} = {}) {
    const t = (ja, en) => english ? en : ja;
    const root = document.createElement("div");
    root.className = "rally-results";
    element.replaceChildren(root);
    const ok = batch.variants.filter(r => !r.error && r.metrics && r.dates?.length);
    const failed = batch.variants.filter(r => !ok.includes(r));
    const name = r => esc(r.id) + " · " + (r.rule === "day" ? t("日足", "Daily") : t("週足", "Weekly"))
      + " " + esc(r.hold) + t("日", "d");
    const failures = failed.map(r => {
      const reason = r.error === "simulation_failed" ? t("損益を計算できませんでした", "Simulation failed") : r.error;
      return `<p class="rr-error">${name(r)}　${esc(reason || t("データなし", "No data"))}</p>`;
    }).join("");
    if (!ok.length) {
      root.innerHTML = failures || t("結果がありません", "No results");
      onSelect?.([]);
      return;
    }
    const byId = id => ok.find(r => r.id === id);
    let chosen = [...new Set(ids || ["FR-03", "FR-08"])].map(byId).filter(Boolean).slice(0, 4);
    if (!chosen.length) chosen = [ok[0]];
    const selection = () => chosen.map(r => r.id);
    const views = {chart:t("チャート","Charts"), compare:t("比較表","Compare"),
      report:t("HTMLレポート","HTML report"), trades:t("取引履歴","Trades")};
    let view = "chart", sort = "id", ascending = true;
    const columns = [
      ["cagr", t("年率","CAGR"), pct], ["max_dd", t("最大DD","Max DD"), pct],
      ["sharpe", t("シャープ比","Sharpe"), number], ["win_rate", t("勝率","Win rate"), pct],
      ["trade_count", t("取引数","Trades"), esc], ["expectancy", t("平均損益率","Mean return"), pct],
      ["final_nav", t("最終資産","Final NAV"), money]
    ];
    const metricList = (r, cols) => '<dl class="rr-kpi">' + cols.map(([key,title,fmt]) =>
      `<div><dt>${title}</dt><dd>${fmt(r.metrics[key])}</dd></div>`).join("") + "</dl>";
    const meta = batch.meta || {};
    const coverage = `#${esc(batch.id)} · ${esc(batch.source)} · ${esc(batch.start)} – ${esc(batch.end)} · ${esc(meta.valid)}/${esc(meta.requested)} ${t("銘柄", "symbols")}`;
    const costs = t(`片道 ${esc(batch.cost_bps)}bp、貸株料 年${esc(batch.borrow_pct)}%`,
      `${esc(batch.cost_bps)}bp per side, ${esc(batch.borrow_pct)}% annual borrow`);
    const adjustments = batch.source === "FMP" ?
      t("FMPの配当調整済み価格を使用。", "Uses dividend-adjusted FMP prices. ") :
      t("CSVの四本値は一貫して調整済みと仮定。", "Assumes consistently adjusted CSV prices. ");
    const caveat = t("過去のシミュレーションです。固定の銘柄一覧と期末までのデータ有無による選別で結果に偏りが生じます。貸株可否・追証は未考慮です。採用前に未使用期間で検証してください。",
      "Historical simulation. The fixed list and coverage requirements through the cutoff can bias results. Borrow availability and margin calls are omitted. Test on held-out data before deciding.");
    function drawdown(m) {
      if (!m.max_dd) return t("下落なし", "No drawdown");
      return t("高値", "Peak") + " " + esc(m.peak_date) + " → " + t("底", "Trough") + " " + esc(m.trough_date) +
        " · " + (m.recovery_date ? t("回復", "Recovered") + " " + esc(m.recovery_date) : t("期末時点で未回復", "Unrecovered at end"));
    }

    function charts() {
      return `<div class="rr-bar">${chosen.map((r, i) =>
        `<button data-primary="${esc(r.id)}" aria-pressed="${!i}"><span style="color:${colors[i]}">●</span> ${name(r)}</button>`).join("")}
        <button data-switch="compare">${t("比較を編集","Edit selection")}</button></div>
        ${metricList(chosen[0], columns.slice(0, 5))}
        <div class="rr-plot" tabindex="0" role="group" aria-label="${t("左右キーで日付を変更","Use left or right arrows to inspect a date")}"></div>
        <p>${esc(chosen[0].id)} · ${drawdown(chosen[0].metrics)}</p>
        <button data-ask>${t("最大DDについて相談する", "Ask about drawdown")}</button>`;
    }

    function compare() {
      const rows = [...ok].sort((a, b) => {
        if (sort === "id") return (ascending ? 1 : -1) * a.id.localeCompare(b.id);
        const x = a.metrics[sort], y = b.metrics[sort];
        if (x == null || y == null) return Number(x == null) - Number(y == null);
        return (ascending ? 1 : -1) * (x - y);
      });
      const head = [["id", t("検証案","Variant")], ...columns].map(([k, label]) =>
        `<th aria-sort="${sort !== k ? "none" : ascending ? "ascending" : "descending"}">
          <button data-sort="${k}">${label}${sort !== k ? "" : ascending ? " ↑" : " ↓"}</button></th>`).join("");
      return `<div class="rr-bar">${t("1〜4案を選択","Choose 1–4 variants")}
        <button data-switch="chart">${t("選択した案を表示","Plot selection")} (${chosen.length})</button></div>
        <div class="rr-scroll"><table><thead><tr>${head}</tr></thead><tbody>${rows.map(r => {
          const checked = chosen.includes(r);
          const lock = checked ? chosen.length === 1 : chosen.length === 4;
          return `<tr><td><label><input type="checkbox" data-pin="${esc(r.id)}"
            ${checked ? "checked" : ""} ${lock ? "disabled" : ""}>${name(r)}</label></td>
            ${columns.map(([k,,fmt]) => "<td>" + fmt(r.metrics[k]) + "</td>").join("")}</tr>`;
        }).join("")}</tbody></table></div>`;
    }

    function trades(r) {
      if (!r.trades.length) return t("取引はありません。","No trades.");
      const labels = english ? ["Symbol","Release","Entry","Exit","Sell","Cover","Net P&L","Return","Notional","Costs","Borrow"] :
        ["銘柄","確定日","売建日","決済日","売値","買戻値","純損益","損益率","売建額","売買費用","貸株料"];
      return `<p>${t("費用控除後。* は期末終値で清算。","Net of costs. * Liquidated at the last close.")}</p>
        <div class="rr-scroll"><table><thead><tr>${labels.map(s => "<th>" + s + "</th>").join("")}</tr></thead>
        <tbody>${[...r.trades].reverse().map(a => `<tr><td>${esc(a.symbol)}</td><td>${esc(a.release)}</td>
          <td>${esc(a.entry)}</td><td>${esc(a.exit)}${a.forced ? "*" : ""}</td><td>${money(a.entry_price)}</td>
          <td>${money(a.exit_price)}</td><td>${money(a.pnl)}</td><td>${pct(a.return_pct)}</td>
          <td>${money(a.notional)}</td><td>${money(a.fees)}</td><td>${money(a.borrow)}</td></tr>`).join("")}</tbody></table></div>`;
    }

    function report(r) {
      const years = new Map();
      let previous = 100000;
      r.dates.forEach((d, i) => years.set(d.slice(0, 4), r.nav[i]));
      const rows = [...years].map(([y, nav]) => {
        const gain = previous > 0 ? pct((nav / previous - 1) * 100) : "—";
        previous = nav;
        return `<tr><td>${esc(y)}</td><td>${money(nav)}</td><td>${gain}</td></tr>`;
      }).join("");
      return `<article><h2>Failed Rally · ${name(r)}</h2><p>${coverage}</p>
        <p>${t("反発失敗後も下落が続くかを検証。確定翌営業日の寄りで売り、指定日数後の寄りで決済。期末は終値で清算。",
          "Does a failed rally lead to further declines? Short at the open after release, cover at the open after the holding period, and close remaining positions at the last close.")}</p>
        <p>${t("初期資金 $100,000。前日純資産の10%ずつ、同時8銘柄まで。","Start $100,000. Each entry uses 10% of prior NAV, up to 8 concurrent positions.")}
        ${costs} · ${t("見送り","Skipped")} ${esc(r.metrics.skipped)}</p>
        <p>${adjustments}${t("配当支払いは別途控除していません。","No separate dividend charge.")}</p>
        ${metricList(r, columns)}${chart([r], 640, t).svg}<p>${drawdown(r.metrics)}</p>
        <table><thead><tr><th>${t("年","Year")}</th><th>${t("期末資産","Ending NAV")}</th>
          <th>${t("期間内リターン","Period return")}</th></tr></thead><tbody>${rows}</tbody></table>
        <p>${t("最終取引日","Last session")} ${esc(meta.last_session)} · ${t("最終確定週","Week cutoff")} ${esc(meta.week_cutoff || "—")}<br>
          ${t("除外銘柄数","Excluded")} ${esc(meta.excluded)}　${esc(meta.excluded_symbols?.join(", "))}</p>
        <details><summary>${t("計算に使用したデータ","Input provenance")} · SHA-256</summary>
          <p>failed-rally-screener · ${t("スクリプトの合成ハッシュ","Composite script hash")} · ${esc(meta.skill_sha || "—")}<br>
          ${t("価格","Prices")} · ${esc(meta.input_sha256 || "—")}<br>
          ${t("銘柄集合","Universe")} · ${esc(meta.universe_sha256 || "—")}<br>
          ${t("取引日","Sessions")} · ${esc(meta.sessions_sha256 || "—")}</p></details>
        <p>${caveat} ${t("費用控除後の平均損益率が正でなければ仮説を見直します。",
          "Revisit the thesis if mean net returns are not positive.")}</p></article>`;
    }

    function download() {
      const html = `<!doctype html><html lang="${english ? "en" : "ja"}"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1"><title>Failed Rally · ${name(chosen[0])}</title>
        <style>body{font:15px/1.6 system-ui,sans-serif;max-width:900px;margin:auto;padding:20px;background:#0f1b2d;color:#e8eef7;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
        dl{display:flex;flex-wrap:wrap;gap:20px}dd{margin:0;font-weight:bold}dt{color:#9fb1c9}table{width:100%;text-align:right}svg{display:block;background:#0f1626;break-inside:avoid}</style>
        <body>${report(chosen[0])}</body></html>`;
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([html], {type:"text/html;charset=utf-8"}));
      a.download = `Failed-Rally-${batch.id}-${chosen[0].id}.html`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 30000);
    }

    function render() {
      const r = chosen[0];
      const picker = `<select aria-label="${t("検証案","Variant")}">${ok.map(v =>
        `<option value="${esc(v.id)}" ${v === r ? "selected" : ""}>${name(v)}</option>`).join("")}</select>`;
      root.innerHTML = `<p>${coverage} · ${costs}</p>${failures}
        <div class="rr-bar rr-tabs">${Object.entries(views).map(([k, v]) =>
          `<button data-view="${k}" aria-pressed="${k === view}">${v}</button>`).join("")}</div>` +
        (view === "chart" ? charts() : view === "compare" ? compare() :
          view === "trades" ? picker + trades(r) :
          `<div class="rr-bar">${picker}<button data-download>${t("HTMLを保存","Save HTML")}</button></div>` + report(r)) +
        (view === "report" ? "" : `<p class="rr-note">${caveat}</p>`);
      if (view === "chart") interactivePlot(root.querySelector(".rr-plot"), chosen, t);
    }

    function activate(id) {
      chosen = [byId(id), ...chosen.filter(r => r.id !== id)].slice(0, 4);
      onSelect?.(selection());
      render();
    }
    root.onchange = e => {
      if (e.target.tagName === "SELECT") return activate(e.target.value);
      const id = e.target.dataset.pin;
      if (!id) return;
      chosen = e.target.checked ? [...chosen, byId(id)] : chosen.filter(r => r.id !== id);
      onSelect?.(selection());
      render();
      root.querySelectorAll("[data-pin]").forEach(box => { if (box.dataset.pin === id) box.focus(); });
    };
    root.onclick = e => {
      const button = e.target.closest("button");
      if (!button) return;
      const d = button.dataset;
      if (d.primary) return activate(d.primary);
      if ("download" in d) return download();
      if ("ask" in d) {
        const prompt = t("最大DDの高値・底・回復日とリスクを説明して。", "Explain peak, trough, recovery and risks for the maximum drawdown.");
        return onAsk?.(`Failed Rally #${batch.id} · ${selection().join(", ")}　${prompt}`, selection());
      }
      if (d.view || d.switch) view = d.view || d.switch;
      if (d.sort) {
        ascending = d.sort === sort ? !ascending : d.sort === "id";
        sort = d.sort;
      }
      render();
      root.querySelector(d.sort ? `[data-sort="${sort}"]` : ".rr-tabs [aria-pressed=true]")?.focus({preventScroll:true});
    };
    render();
    onSelect?.(selection());
  }
  return {mount};
})();
