export function parseZoneMap(srLevels, bufPts = 8) {
    const d1 = [...(srLevels?.["1d"] || [])].map(Number).filter(Number.isFinite).sort((a, b) => a - b);
    const w1 = [...(srLevels?.["1w"] || [])].map(Number).filter(Number.isFinite).sort((a, b) => a - b);
    const zones = [];

    if (d1.length >= 2) {
        const s1 = d1[0];
        const r1 = d1[d1.length - 1];
        zones.push({ id: `S1_${s1}`, label: `S1 ${s1}`, price: s1, tf: "1d", side: "SHORT", buf: bufPts });

        for (let i = 1; i < d1.length - 1; i++) {
            const mid = d1[i];
            zones.push({ id: `MID_${mid}`, label: `MID ${mid}`, price: mid, tf: "1d", side: null, buf: 0 });
        }

        zones.push({ id: `R1_${r1}`, label: `R1 ${r1}`, price: r1, tf: "1d", side: "LONG", buf: bufPts });
    }

    w1.forEach((px, idx) => {
        zones.push({ id: `W1_${idx}_${px}`, label: `1w ${px}`, price: px, tf: "1w", side: null, buf: 0 });
    });

    return zones;
}

export function isZoneLocked(zone, lockedZones = []) {
    const set = new Set((lockedZones || []).map(String));
    if (set.has(zone.id)) return true;
    const priceStr = String(zone.price);
    return [...set].some((entry) => entry.includes(priceStr));
}

export function drawSessionZones(ctx, plot, yForPrice, state) {
    const { left, right, top, bottom } = plot;
    const zones = parseZoneMap(state.sr_levels, state.entry_buf_pts ?? 8);
    const lockedZones = state.locked_zones || [];

    ctx.save();
    ctx.beginPath();
    ctx.rect(left, top, right - left, bottom - top);
    ctx.clip();

    for (const z of zones) {
        const y = yForPrice(z.price);
        if (!Number.isFinite(y) || y < top - 30 || y > bottom + 30) continue;

        const locked = isZoneLocked(z, lockedZones);
        const bandHalf = z.buf > 0 ? Math.max(4, Math.abs(yForPrice(z.price + z.buf) - y)) : 4;

        ctx.fillStyle = locked
            ? "rgba(239, 68, 68, 0.12)"
            : z.tf === "1w"
                ? "rgba(148, 163, 184, 0.05)"
                : z.side === "LONG"
                    ? "rgba(34, 211, 238, 0.08)"
                    : z.side === "SHORT"
                        ? "rgba(251, 191, 36, 0.08)"
                        : "rgba(148, 163, 184, 0.05)";
        ctx.fillRect(left, y - bandHalf, right - left, bandHalf * 2);

        ctx.setLineDash(z.tf === "1w" ? [3, 6] : [6, 5]);
        ctx.lineWidth = locked ? 1.6 : 1.25;
        ctx.strokeStyle = locked
            ? "rgba(248, 113, 113, 0.9)"
            : z.side === "LONG"
                ? "rgba(34, 211, 238, 0.85)"
                : z.side === "SHORT"
                    ? "rgba(251, 191, 36, 0.85)"
                    : "rgba(148, 163, 184, 0.55)";
        ctx.beginPath();
        ctx.moveTo(left, y);
        ctx.lineTo(right, y);
        ctx.stroke();

        ctx.setLineDash([]);
        const badgeText = locked ? `LOCKED · ${z.label}` : z.label;
        ctx.font = "600 11px ui-monospace, SFMono-Regular, Menlo, monospace";
        const padX = 7;
        const boxW = ctx.measureText(badgeText).width + padX * 2;
        const boxH = 20;
        const bx = Math.max(left + 6, right - boxW - 8);
        const by = Math.min(bottom - boxH - 4, Math.max(top + 4, y - boxH / 2));

        ctx.fillStyle = locked ? "rgba(127, 29, 29, 0.94)" : "rgba(15, 23, 42, 0.9)";
        ctx.fillRect(bx, by, boxW, boxH);
        ctx.strokeStyle = locked ? "rgba(248, 113, 113, 0.8)" : "rgba(71, 85, 105, 0.75)";
        ctx.lineWidth = 1;
        ctx.strokeRect(bx, by, boxW, boxH);

        ctx.fillStyle = locked ? "#fecaca" : "#e2e8f0";
        ctx.fillText(badgeText, bx + padX, by + 14);
    }

    ctx.restore();
}

export function drawTradeSlippageMarkers(ctx, plot, xForTs, yForPrice, trades = []) {
    const { left, right, top, bottom } = plot;
    ctx.save();
    ctx.beginPath();
    ctx.rect(left, top, right - left, bottom - top);
    ctx.clip();

    for (const t of trades) {
        const entryPx = Number(t.entry_fill_px ?? t.entry_signal_px);
        const exitPx = Number(t.exit_fill_px ?? t.exit_signal_px);
        const xEntry = xForTs(t.entry_ts || t.exit_ts);
        const xExit = xForTs(t.exit_ts || t.entry_ts);
        const yEntry = yForPrice(entryPx);
        const yExit = yForPrice(exitPx);

        if (![xEntry, xExit, yEntry, yExit].every(Number.isFinite)) continue;

        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = "rgba(248, 113, 113, 0.65)";
        ctx.lineWidth = 1.25;
        ctx.beginPath();
        ctx.moveTo(xEntry, yEntry);
        ctx.lineTo(xExit, yExit);
        ctx.stroke();
        ctx.setLineDash([]);

        ctx.fillStyle = "#38bdf8";
        ctx.beginPath();
        ctx.arc(xEntry, yEntry, 4, 0, Math.PI * 2);
        ctx.fill();

        const isStop = String(t.exit_reason || t.exit || "").toUpperCase() === "STOP";
        ctx.strokeStyle = isStop ? "#ef4444" : "#fbbf24";
        ctx.lineWidth = 2;
        const r = 5.5;
        ctx.beginPath();
        ctx.moveTo(xExit - r, yExit - r);
        ctx.lineTo(xExit + r, yExit + r);
        ctx.moveTo(xExit + r, yExit - r);
        ctx.lineTo(xExit - r, yExit + r);
        ctx.stroke();
    }

    ctx.restore();
}

export function renderZonePanel(containerId, state) {
    const host = document.getElementById(containerId);
    if (!host) return;

    const lockedZones = state.locked_zones || [];
    const remaining = Number(state.loss_cap_remaining_inr ?? (state.realized_pnl_inr - state.loss_cap_inr));
    const blocked = Boolean(state.headroom_blocks_entry);

    const chipsHtml = lockedZones.length
        ? lockedZones.map((z) => `<span class="lock-chip">LOCKED · ${escapeHtml(String(z))}</span>`).join("")
        : `<span class="lock-chip lock-chip--clear">None locked</span>`;

    const pillClass = blocked ? "headroom-pill--blocked" : "headroom-pill--ok";
    const pillText = Number.isFinite(remaining)
        ? `${blocked ? "BLOCKED" : "OK"} · ₹${remaining.toFixed(0)} buffer`
        : "Buffer N/A";

    host.innerHTML = `
    <div class="zone-panel-card">
      <div class="zone-panel-header">
        <span>Session Zone Locks</span>
        <span class="headroom-pill ${pillClass}">${pillText}</span>
      </div>
      <div class="lock-chips">${chipsHtml}</div>
    </div>
  `;
}

function escapeHtml(s) {
    return s
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;");
}