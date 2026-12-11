'use client';

/**
 * /netting — Scrip Netting (same-day buy and sell).
 *
 * DSE plans to allow buying and selling the same share on the same day from
 * 17 Dec 2026, at first for 28 of the DS30 stocks. This page shows only those
 * stocks, live, with the numbers a day trader looks at (EMA 9 / EMA 21, RSI,
 * day range, today's average price), and the two paper robots that trade them
 * with pretend money on every price tick.
 *
 * Reads /api/netting (src/day_trader.py). The server watches prices every
 * 30 seconds while the market is open; this page only looks.
 */

import { Fragment, useEffect, useMemo, useRef, useState } from 'react';
import axios from 'axios';
import { Zap, RefreshCw, ChevronDown, ChevronRight } from 'lucide-react';
import FullAnalysisModal from '../components/FullAnalysisModal';
import { niceDate } from '../components/sellPlan';

const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

interface StockRow {
  ticker: string; sector: string; traded: boolean; usual_range: number | null; room: boolean;
  held_by: string[]; category?: string | null; ycp?: number; dip_level?: number;
  ltp?: number; pct?: number; open?: number; high?: number; low?: number; range_pct?: number; pos?: number;
  vwap?: number; vs_vwap?: number; value_mn?: number; trades?: number; pace?: number | null; to_dip?: number;
  trend?: 'UP' | 'DOWN' | null; cross?: 'UP' | 'DOWN' | null; rsi?: number | null; bars?: number; spark?: number[];
}

interface DayPosition {
  id: number; ticker: string; sector: string | null; qty: number; buy_price: number; buy_time: string | null;
  buy_date: string; buy_cost: number; price: number; value: number; pnl: number; pnl_pct: number;
  target: number | null; stop: number | null; why: string[]; practice: boolean;
}

interface DayTrade {
  id: number; ticker: string; qty: number; buy_price: number; buy_time: string | null; sell_price: number;
  sell_time: string | null; date: string; pnl: number; pnl_pct: number; minutes: number | null;
  sell_code: string | null; sell_label: string; why: string[]; practice: boolean;
}

interface DiaryRow { id: number; date: string; time: string | null; kind: string; ticker: string | null; text: string; pnl: number | null }

interface Robot {
  book: string; name: string; emoji: string; line: string; rules: string[];
  tested: { text: string; win: number; avg: number; n: number };
  account: {
    start_cash: number; started_on: string; cash: number; holdings: number; equity: number; pnl: number;
    pnl_pct: number; realized: number; fees: number; slots: number; slots_used: number;
  };
  today: { trades: number; pnl: number; bought: number };
  stats: {
    closed: number; wins: number; losses: number; win_rate: number | null; avg_pct: number | null;
    avg_win_pct: number | null; avg_loss_pct: number | null;
  };
  positions: DayPosition[]; trades: DayTrade[];
  curve: { date: string; equity: number; trades: number; pnl: number | null; ds30_pct: number | null }[];
  diary: DiaryRow[];
}

interface NettingResponse {
  updated_at: string; tick_at: string | null; feed_ok: boolean | null; as_of: string | null; live: boolean;
  clock: { phase: string; trading_day: boolean; open: string; close: string; post: string; next_date: string | null };
  netting: { start: string; started: boolean; days_to: number; count: number };
  market: { ds30: number | null; ds30_pct: number | null; dsex_pct: number | null; up: number; down: number; flat: number };
  stocks: StockRow[]; robots: Robot[];
  study: {
    period: string; stocks: number; round_trip_pct: number; range_median: number; days_over_3: number;
    perfect_avg: number; open_close: { win: number; avg: number };
    dip: { pct: number; win: number; avg: number; n: number };
    up: { pct: number; win: number; avg: number; n: number; top_avg: number };
  };
  rules: { fee_pct: number; round_trip_pct: number; slots: number; dip_pct: number; poll_secs: number; bar_min: number; room_pct: number; exit_at: string };
}

type SortKey = 'move' | 'up' | 'down' | 'sector' | 'active';

const tk = (v: number | null | undefined) => (v == null ? '—' : `${Math.round(v).toLocaleString()} Tk`);
const signedTk = (v: number | null | undefined) =>
  v == null ? '—' : `${v >= 0 ? '+' : '−'}${Math.abs(Math.round(v)).toLocaleString()} Tk`;
const pct = (v: number | null | undefined, d = 1) => (v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(d)}%`);
const tone = (v: number | null | undefined) =>
  v == null ? 'text-gray-500' : v > 0 ? 'text-emerald-400' : v < 0 ? 'text-red-400' : 'text-gray-300';
const span = (m: number | null) => (m == null ? '—' : m >= 60 ? `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m` : `${m}m`);

const DIARY_UI: Record<string, { label: string; cls: string }> = {
  BUY: { label: 'BUY', cls: 'bg-emerald-700 text-white' },
  SELL: { label: 'SELL', cls: 'bg-rose-700 text-white' },
  SKIP: { label: 'SKIP', cls: 'bg-gray-600 text-gray-100' },
  WAIT: { label: 'WAIT', cls: 'bg-amber-700 text-white' },
  NOTE: { label: 'NOTE', cls: 'bg-gray-700 text-gray-200' },
  START: { label: 'START', cls: 'bg-orange-700 text-white' },
};

/** Today's price line. The dashed line is yesterday's close. */
function Spark({ pts, base }: { pts: number[]; base?: number }) {
  if (!pts || pts.length < 2) return <span className="text-gray-700 text-xs">—</span>;
  const W = 96, H = 26;
  const all = base ? [...pts, base] : pts;
  const lo = Math.min(...all), hi = Math.max(...all);
  const y = (v: number) => (hi === lo ? H / 2 : 2 + (1 - (v - lo) / (hi - lo)) * (H - 4));
  const x = (i: number) => (i / (pts.length - 1)) * W;
  const up = base != null ? pts[pts.length - 1] >= base : pts[pts.length - 1] >= pts[0];
  return (
    <svg viewBox={`0 0 ${W} ${H}`} width={W} height={H} role="img" aria-label="Today's price line">
      {base != null && <line x1={0} x2={W} y1={y(base)} y2={y(base)} stroke="#4b5563" strokeWidth={1} strokeDasharray="2 3" />}
      <polyline points={pts.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ')} fill="none"
        stroke={up ? '#34d399' : '#f87171'} strokeWidth={1.6} />
    </svg>
  );
}

/** Where the price sits between today's low and high. */
function RangeBar({ r }: { r: StockRow }) {
  if (!r.traded || r.low == null || r.high == null) return <span className="text-gray-600 text-xs">not traded yet</span>;
  return (
    <div className="w-28" title={`Low ${r.low} · high ${r.high} · now ${r.ltp}`}>
      <div className="relative h-1.5 bg-gray-700 rounded">
        <div className="absolute -top-[3px] w-1 h-3 rounded bg-gray-100" style={{ left: `calc(${Math.min(Math.max(r.pos ?? 50, 0), 100)}% - 2px)` }} />
      </div>
      <div className="flex justify-between text-[10px] text-gray-500 mt-1 tabular-nums">
        <span>{r.low}</span><span className="text-gray-400">{r.range_pct?.toFixed(1)}%</span><span>{r.high}</span>
      </div>
    </div>
  );
}

function RobotCard({ r, picked, onPick }: { r: Robot; picked: boolean; onPick: () => void }) {
  const a = r.account, s = r.stats;
  return (
    <button onClick={onPick}
      className={`text-left rounded-lg p-4 border transition w-full ${picked ? 'border-orange-500 bg-orange-950/20' : 'border-gray-700 bg-gray-800/40 hover:border-gray-500'}`}>
      <div className="flex items-start justify-between gap-2">
        <div>
          <div className="text-lg font-bold text-gray-100">{r.emoji} {r.name}</div>
          <div className="text-xs text-gray-400">{r.line}</div>
        </div>
        <div className="text-right shrink-0">
          <div className={`text-2xl font-bold tabular-nums ${a.pnl >= 0 ? 'text-emerald-300' : 'text-red-300'}`}>{tk(a.equity)}</div>
          <div className={`text-xs ${tone(a.pnl)}`}>{signedTk(a.pnl)} ({pct(a.pnl_pct, 2)})</div>
        </div>
      </div>
      <div className="mt-3 grid grid-cols-4 gap-2 text-xs">
        <div><div className="text-gray-500">Today</div><div className={`font-bold ${tone(r.today.trades ? r.today.pnl : null)}`}>{r.today.trades ? signedTk(r.today.pnl) : '—'}</div><div className="text-[10px] text-gray-500">{r.today.trades} sold · {r.today.bought} bought</div></div>
        <div><div className="text-gray-500">Holding</div><div className="font-bold text-gray-200">{a.slots_used} of {a.slots}</div><div className="text-[10px] text-gray-500">cash {tk(a.cash)}</div></div>
        <div><div className="text-gray-500">Trades</div><div className="font-bold text-gray-200">{s.closed}</div><div className="text-[10px] text-gray-500">{s.closed ? `${s.wins} won · ${s.losses} lost` : 'none yet'}</div></div>
        <div><div className="text-gray-500">Per trade</div><div className={`font-bold ${tone(s.avg_pct)}`}>{pct(s.avg_pct, 2)}</div><div className="text-[10px] text-gray-500">costs paid {tk(a.fees)}</div></div>
      </div>
      <div className="mt-3 text-[11px] text-amber-200/90 bg-amber-950/30 border border-amber-800/50 rounded px-2 py-1">
        🧪 {r.tested.text}
      </div>
    </button>
  );
}

export default function NettingPage() {
  const [data, setData] = useState<NettingResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [book, setBook] = useState<string>('DIP');
  const [sort, setSort] = useState<SortKey>('move');
  const [active, setActive] = useState<string | null>(null);
  const [openPos, setOpenPos] = useState<number | null>(null);
  const [allTrades, setAllTrades] = useState(false);
  const [allDiary, setAllDiary] = useState(false);
  const liveRef = useRef(false);
  const lastRef = useRef(0);

  const load = async (silent: boolean) => {
    try {
      const res = await axios.get<NettingResponse>(`${API_URL}/api/netting`);
      setData(res.data);
      liveRef.current = res.data.live || res.data.clock.phase === 'pre';
      lastRef.current = Date.now();
      setError(null);
    } catch {
      if (!silent) setError('Could not load the page.');
    } finally {
      if (!silent) setLoading(false);
    }
  };
  const refresh = () => { setLoading(true); void load(false); };

  useEffect(() => {
    void load(false);
    // Every 15 s while the market is open; once a minute otherwise.
    const id = setInterval(() => {
      if (!liveRef.current && Date.now() - lastRef.current < 60000) return;
      void load(true);
    }, 15000);
    return () => clearInterval(id);
  }, []);

  const rows = useMemo(() => {
    const xs = [...(data?.stocks ?? [])];
    const v = (r: StockRow) => r.pct ?? 0;
    if (sort === 'move') xs.sort((a, b) => Math.abs(v(b)) - Math.abs(v(a)));
    else if (sort === 'up') xs.sort((a, b) => v(b) - v(a));
    else if (sort === 'down') xs.sort((a, b) => v(a) - v(b));
    else if (sort === 'active') xs.sort((a, b) => (b.pace ?? 0) - (a.pace ?? 0));
    return xs;                                              // 'sector' = the server's order
  }, [data, sort]);

  const robot = data?.robots.find((r) => r.book === book) ?? data?.robots[0];
  const diaryDays = useMemo(() => {
    const groups: { date: string; rows: DiaryRow[] }[] = [];
    for (const row of robot?.diary ?? []) {
      const g = groups[groups.length - 1];
      if (g && g.date === row.date) g.rows.unshift(row);
      else groups.push({ date: row.date, rows: [row] });
    }
    return groups;
  }, [robot]);
  const shownDays = allDiary ? diaryDays : diaryDays.slice(0, 6);
  const st = data?.study;
  const m = data?.market;
  const emoji = (b: string) => data?.robots.find((r) => r.book === b)?.emoji ?? '🤖';

  return (
    <main className="min-h-screen bg-gray-900 text-gray-100 p-4 md:p-8">
      <header className="mb-5 flex flex-col md:flex-row justify-between items-start md:items-center border-b border-gray-700 pb-4 gap-4">
        <div>
          <h1 className="text-3xl font-bold text-orange-300 flex items-center gap-2">
            <Zap className="w-8 h-8" /> Scrip Netting
          </h1>
          <p className="text-gray-500 text-sm">
            Buy and sell the same share on the same day. Only {data?.netting.count ?? 28} stocks. Two robots trade them with pretend money.
          </p>
        </div>
        <div className="flex gap-3 flex-wrap items-center text-sm">
          {data && (
            <span className="text-gray-400 flex items-center gap-2">
              {data.live ? (
                <>
                  <span className="text-[10px] bg-red-600 text-white px-1.5 py-0.5 rounded font-bold">LIVE</span>
                  <span>prices at {data.tick_at ?? '—'}</span>
                </>
              ) : (
                <span>
                  {data.clock.phase === 'pre' ? `Market opens at ${data.clock.open}` : 'Market closed'}
                  {data.as_of ? ` · prices of ${niceDate(data.as_of)}` : ''}
                </span>
              )}
              {data.feed_ok === false && <span className="text-amber-400 text-xs" title="The last look at DSE's price feed failed. It retries by itself.">⚠ feed down</span>}
            </span>
          )}
          {m && m.ds30_pct != null && (
            <span className="text-gray-400">DS30 <b className={tone(m.ds30_pct)}>{pct(m.ds30_pct, 2)}</b>
              <span className="text-gray-600"> · {m.up}▲ {m.down}▼</span></span>
          )}
          <button onClick={refresh} className="bg-blue-600 hover:bg-blue-700 px-3 py-1.5 rounded flex items-center gap-2 transition">
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} /> Refresh
          </button>
        </div>
      </header>

      {error && <div className="mb-4 bg-red-950/40 border border-red-700 rounded p-3 text-sm text-red-300">{error}</div>}
      {loading && !data && <div className="text-gray-500 text-sm">Loading the 28 stocks…</div>}

      {data && st && robot && (
        <>
          {/* 1 — WHAT IT IS + THE HONEST TEST */}
          <section className="mb-5 grid gap-3 lg:grid-cols-2">
            <div className="border border-orange-700/60 bg-orange-950/20 rounded-lg p-4 text-sm">
              <div className="font-bold text-orange-200 mb-2">
                {data.netting.started ? '✅ Scrip netting has started' : `⏳ Starts ${niceDate(data.netting.start)} — in ${data.netting.days_to} day${data.netting.days_to === 1 ? '' : 's'} (planned)`}
              </div>
              <ul className="space-y-1 text-xs text-gray-300 leading-relaxed">
                <li>🔁 <b>Buy and sell the same day.</b> Today you must wait 2 days (T+2).</li>
                <li>📋 <b>Only these {data.netting.count} stocks</b> at the start — big DS30 companies. DSE can change the list.</li>
                <li>💸 <b>You pay twice:</b> commission on the buy and on the sell — about {data.rules.round_trip_pct}% together.</li>
                <li>🚫 <b>No short selling.</b> You can only sell shares you own.</li>
                <li>📦 <b>Not sold the same day?</b> Then it is a normal buy: you can sell 2 market days later.</li>
                {!data.netting.started && <li>🕓 The date is DSE&apos;s plan; the regulator&apos;s final OK was still pending. Ask your broker before the first trade.</li>}
              </ul>
            </div>
            <div className="border border-amber-700/60 bg-amber-950/20 rounded-lg p-4 text-sm">
              <div className="font-bold text-amber-200 mb-2">🧪 Tested before you try it — {st.period}, {st.stocks} stocks</div>
              <ul className="space-y-1 text-xs text-gray-300 leading-relaxed">
                <li>📏 These stocks move about <b>{st.range_median.toFixed(0)}%</b> in a day. A round trip costs <b>{st.round_trip_pct}%</b>.</li>
                <li>📉 Buy a {st.dip.pct}% dip, sell at the close: <b className="text-red-300">{pct(st.dip.avg, 2)}</b> a trade (won {st.dip.win}%).</li>
                <li>📈 Buy a stock already up {st.up.pct}%, sell at the close: <b className="text-red-300">{pct(st.up.avg, 1)}</b> a trade (won {st.up.win}%).</li>
                <li>🎯 Same buy, sold at the day&apos;s exact top: only <b>{pct(st.up.top_avg, 1)}</b>.</li>
                <li>🏆 Buy the exact low and sell the exact high every day: <b>{pct(st.perfect_avg, 1)}</b>. Nobody can do that.</li>
              </ul>
              <div className="mt-2 text-xs text-amber-100">
                <b>So:</b> every simple same-day rule lost money after costs. Watch the robots here first. Do not day-trade real money on this yet.
              </div>
            </div>
          </section>

          {/* 2 — THE ROBOTS */}
          <section className="mb-6">
            <h2 className="text-lg font-bold text-gray-200 mb-2">The two robots <span className="text-gray-500 font-normal text-sm">— pretend money, real prices, a look every {data.rules.poll_secs} seconds</span></h2>
            <div className="grid gap-3 lg:grid-cols-2">
              {data.robots.map((r) => <RobotCard key={r.book} r={r} picked={r.book === robot.book} onPick={() => { setBook(r.book); setAllTrades(false); setAllDiary(false); }} />)}
            </div>

            <div className="mt-3 border border-gray-700 bg-gray-800/40 rounded-lg p-3 sm:p-4 min-w-0">
              <div className="flex flex-wrap items-baseline justify-between gap-2 mb-3">
                <div className="font-bold text-gray-100">{robot.emoji} {robot.name}
                  <span className="text-gray-500 font-normal text-xs ml-2">started with {tk(robot.account.start_cash)} on {niceDate(robot.account.started_on)}</span>
                </div>
                {!data.netting.started && <span className="text-[10px] border border-amber-700 text-amber-300 px-1.5 py-0.5 rounded font-bold">PRACTICE UNTIL {niceDate(data.netting.start).toUpperCase()}</span>}
              </div>

              <div className="grid gap-4 lg:grid-cols-3">
                <div className="lg:col-span-2 space-y-4 min-w-0">
                  {/* holding now */}
                  <div>
                    <div className="text-xs font-bold text-gray-400 mb-1">HOLDING NOW ({robot.positions.length})</div>
                    {robot.positions.length === 0 ? (
                      <div className="text-xs text-gray-500 bg-gray-900/40 border border-gray-700/60 rounded p-3">
                        Nothing. All {tk(robot.account.cash)} is in cash.
                      </div>
                    ) : (
                      <div className="overflow-x-auto border border-gray-700/60 rounded">
                        <table className="text-left text-sm w-full min-w-[560px]">
                          <thead><tr className="text-gray-500 text-xs border-b border-gray-700">
                            <th className="p-2 pl-3">STOCK</th><th className="p-2">BOUGHT</th><th className="p-2 text-right">NOW</th>
                            <th className="p-2 text-right" title="What selling right now would leave, after both costs">IF SOLD NOW</th>
                            <th className="p-2 text-right">TARGET</th><th className="p-2 text-right">STOP</th>
                          </tr></thead>
                          <tbody>
                            {robot.positions.map((p) => (
                              <Fragment key={p.id}>
                                <tr onClick={() => setOpenPos(openPos === p.id ? null : p.id)} className="border-b border-gray-700/50 hover:bg-orange-900/10 cursor-pointer">
                                  <td className="p-2 pl-3 font-bold text-emerald-300 whitespace-nowrap">
                                    <span className="inline-flex items-center gap-1">
                                      {openPos === p.id ? <ChevronDown className="w-3.5 h-3.5 text-gray-500" /> : <ChevronRight className="w-3.5 h-3.5 text-gray-500" />}{p.ticker}
                                    </span>
                                  </td>
                                  <td className="p-2 whitespace-nowrap text-gray-300">{p.buy_time ?? ''} <span className="text-[11px] text-gray-500">{p.qty} × {p.buy_price}</span></td>
                                  <td className="p-2 text-right tabular-nums font-bold">{p.price}</td>
                                  <td className={`p-2 text-right tabular-nums whitespace-nowrap ${tone(p.pnl)}`}><b>{signedTk(p.pnl)}</b> <span className="text-[11px]">{pct(p.pnl_pct)}</span></td>
                                  <td className="p-2 text-right tabular-nums text-yellow-200">{p.target ?? '—'}</td>
                                  <td className="p-2 text-right tabular-nums text-red-300">{p.stop ?? '—'}</td>
                                </tr>
                                {openPos === p.id && (
                                  <tr className="bg-gray-900/40 border-b border-gray-700/50"><td colSpan={6} className="p-3 pl-7 text-xs text-gray-300">
                                    <b className="text-gray-200">Why it bought:</b> {p.why.join(' ') || '—'}
                                    <button onClick={(e) => { e.stopPropagation(); setActive(p.ticker); }} className="ml-2 text-cyan-300 underline">full analysis</button>
                                  </td></tr>
                                )}
                              </Fragment>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </div>

                  {/* finished trades */}
                  <div>
                    <div className="text-xs font-bold text-gray-400 mb-1">
                      FINISHED TRADES ({robot.trades.length})
                      {robot.stats.closed > 0 && (
                        <span className="ml-2 font-normal text-gray-500">
                          won {robot.stats.win_rate?.toFixed(0)}% · average win <b className="text-emerald-300">{pct(robot.stats.avg_win_pct)}</b> · average loss <b className="text-red-300">{pct(robot.stats.avg_loss_pct)}</b>
                        </span>
                      )}
                    </div>
                    {robot.trades.length === 0 ? (
                      <div className="text-xs text-gray-500 bg-gray-900/40 border border-gray-700/60 rounded p-3">No trade finished yet.</div>
                    ) : (
                      <div className="overflow-x-auto border border-gray-700/60 rounded">
                        <table className="text-left text-sm w-full min-w-[620px]">
                          <thead><tr className="text-gray-500 text-xs border-b border-gray-700">
                            <th className="p-2 pl-3">DAY</th><th className="p-2">STOCK</th><th className="p-2">BOUGHT</th><th className="p-2">SOLD</th>
                            <th className="p-2 text-right">HELD</th><th className="p-2 text-right">PROFIT</th><th className="p-2">WHY IT SOLD</th>
                          </tr></thead>
                          <tbody>
                            {(allTrades ? robot.trades : robot.trades.slice(0, 12)).map((t) => (
                              <tr key={t.id} className="border-b border-gray-700/50" title={t.why.join(' ')}>
                                <td className="p-2 pl-3 whitespace-nowrap text-gray-400 text-xs">{niceDate(t.date)}</td>
                                <td className="p-2 font-bold"><button onClick={() => setActive(t.ticker)} className="hover:underline">{t.ticker}</button></td>
                                <td className="p-2 whitespace-nowrap text-gray-300">{t.buy_time ?? ''} <span className="text-[11px] text-gray-500">{t.qty} × {t.buy_price}</span></td>
                                <td className="p-2 whitespace-nowrap text-gray-300">{t.sell_time ?? ''} <span className="text-[11px] text-gray-500">at {t.sell_price}</span></td>
                                <td className="p-2 text-right tabular-nums text-gray-400 text-xs">{span(t.minutes)}</td>
                                <td className={`p-2 text-right tabular-nums whitespace-nowrap ${tone(t.pnl)}`}><b>{signedTk(t.pnl)}</b> <span className="text-[11px]">{pct(t.pnl_pct)}</span></td>
                                <td className="p-2 text-xs text-gray-300">{t.sell_label}</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                    {!allTrades && robot.trades.length > 12 && (
                      <button onClick={() => setAllTrades(true)} className="mt-1 text-xs text-cyan-300 underline">Show all {robot.trades.length}</button>
                    )}
                  </div>

                  {/* diary */}
                  <div>
                    <div className="text-xs font-bold text-gray-400 mb-1">DIARY — WHAT IT DID, AND WHY</div>
                    <div className="border border-gray-700/60 rounded divide-y divide-gray-700/60 bg-gray-900/30">
                      {shownDays.map((d) => (
                        <div key={d.date} className="p-3">
                          <div className="text-xs font-bold text-gray-300 mb-1.5">{niceDate(d.date)}</div>
                          <ul className="space-y-1.5">
                            {d.rows.map((row) => {
                              const ui = DIARY_UI[row.kind] ?? DIARY_UI.NOTE;
                              const cls = row.kind === 'SELL' && row.pnl != null ? (row.pnl >= 0 ? 'bg-emerald-700 text-white' : 'bg-rose-700 text-white') : ui.cls;
                              return (
                                <li key={row.id} className="flex items-start gap-2 text-xs">
                                  <span className="text-gray-600 w-10 shrink-0 tabular-nums">{row.time ?? ''}</span>
                                  <span className={`text-[9px] px-1.5 py-0.5 rounded font-bold shrink-0 w-11 text-center ${cls}`}>{ui.label}</span>
                                  <span className={row.kind === 'SKIP' || row.kind === 'NOTE' ? 'text-gray-400' : 'text-gray-200'}>{row.text}</span>
                                </li>
                              );
                            })}
                          </ul>
                        </div>
                      ))}
                      {diaryDays.length === 0 && <div className="p-3 text-xs text-gray-500">Nothing written yet.</div>}
                    </div>
                    {diaryDays.length > shownDays.length && (
                      <button onClick={() => setAllDiary(true)} className="mt-1 text-xs text-cyan-300 underline">Show all {diaryDays.length} days</button>
                    )}
                  </div>
                </div>

                {/* rules */}
                <div className="space-y-3 text-xs min-w-0">
                  <div className="bg-gray-900/40 border border-gray-700/60 rounded p-3">
                    <div className="font-bold text-gray-200 mb-1.5">How {robot.name} trades</div>
                    <ul className="space-y-1.5 text-gray-300 leading-relaxed">
                      {robot.rules.map((x) => <li key={x}>• {x}</li>)}
                      <li>• Never keeps a trade overnight: sells from {data.rules.exit_at}.</li>
                      <li>• Pays {data.rules.fee_pct}% on every buy and every sell.</li>
                      <li>• Buys and sells at the price it sees. No real orders.</li>
                    </ul>
                  </div>
                  <div className="bg-gray-900/40 border border-gray-700/60 rounded p-3 text-gray-400 leading-relaxed">
                    <div className="font-bold text-gray-200 mb-1.5">How to read this</div>
                    <ul className="space-y-1.5">
                      <li>• Two styles, same stocks, same money. See which one loses less — or wins.</li>
                      <li>• Judge after 30+ trades, not after 3.</li>
                      <li>• The app now saves every minute of these prices, so the rules can be tested properly in a few weeks.</li>
                    </ul>
                  </div>
                </div>
              </div>
            </div>
          </section>

          {/* 3 — THE STOCKS */}
          <section className="mb-6">
            <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
              <h2 className="text-lg font-bold text-gray-200">The {data.netting.count} stocks</h2>
              <div className="flex items-center gap-1 text-xs">
                <span className="text-gray-500 mr-1">Sort:</span>
                {([['move', 'Biggest move'], ['up', 'Up most'], ['down', 'Down most'], ['active', 'Busiest'], ['sector', 'Sector']] as [SortKey, string][]).map(([k, label]) => (
                  <button key={k} onClick={() => setSort(k)}
                    className={`px-2 py-1 rounded border transition ${sort === k ? 'bg-orange-600 border-orange-500 text-white' : 'border-gray-700 text-gray-400 hover:text-white'}`}>{label}</button>
                ))}
              </div>
            </div>
            <div className="overflow-x-auto bg-gray-800/40 border border-gray-700 rounded-lg">
              <table className="text-left text-sm min-w-[1060px] w-full">
                <thead>
                  <tr className="text-gray-500 text-xs border-b border-gray-700">
                    <th className="p-2 pl-3">STOCK</th>
                    <th className="p-2 text-right">PRICE</th>
                    <th className="p-2 text-right">TODAY</th>
                    <th className="p-2" title="Today's low and high, and where the price is now">DAY RANGE</th>
                    <th className="p-2" title="Today's price line. Dashed = yesterday's close.">TODAY&apos;S LINE</th>
                    <th className="p-2" title={`EMA 9 vs EMA 21 on ${data.rules.bar_min}-minute bars. Up = the fast average is above the slow one.`}>TREND</th>
                    <th className="p-2 text-right" title="RSI on the same bars. Above 70 = stretched up, below 30 = stretched down.">RSI</th>
                    <th className="p-2 text-right" title="Price now vs today's average traded price. Above = buyers are paying up.">VS AVG PRICE</th>
                    <th className="p-2 text-right" title="Money traded so far vs what is usual by this time of day">ACTIVITY</th>
                    <th className="p-2" title={`How far it usually moves in a day. Under ${data.rules.room_pct}% cannot cover the ${data.rules.round_trip_pct}% cost.`}>USUAL MOVE</th>
                    <th className="p-2 text-right" title={`${data.rules.dip_pct}% below yesterday's close — where the Dip buyer buys`}>DIP BUY AT</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r) => (
                    <tr key={r.ticker} className="border-b border-gray-700/50 hover:bg-orange-900/10 transition">
                      <td className="p-2 pl-3 whitespace-nowrap">
                        <button onClick={() => setActive(r.ticker)} className="font-bold text-emerald-300 hover:underline">{r.ticker}</button>
                        {r.held_by.map((b) => <span key={b} className="ml-1" title={`Held by a robot (${b})`}>{emoji(b)}</span>)}
                        <div className="text-[10px] text-gray-500">{r.sector}</div>
                      </td>
                      <td className="p-2 text-right tabular-nums font-bold text-gray-100">{r.traded ? r.ltp : <span className="text-gray-600 font-normal">{r.ycp ?? '—'}</span>}</td>
                      <td className={`p-2 text-right tabular-nums font-bold ${tone(r.traded ? r.pct : null)}`}>{r.traded ? pct(r.pct, 2) : '—'}</td>
                      <td className="p-2"><RangeBar r={r} /></td>
                      <td className="p-2"><Spark pts={r.spark ?? []} base={r.ycp} /></td>
                      <td className="p-2 whitespace-nowrap text-xs">
                        {r.trend == null ? <span className="text-gray-600" title="Needs about 2.5 hours of price bars first">collecting…</span>
                          : r.trend === 'UP' ? <span className="text-emerald-400 font-bold">▲ Up</span>
                          : <span className="text-red-400 font-bold">▼ Down</span>}
                        {r.cross === 'UP' && <span className="ml-1 text-[9px] bg-emerald-800 text-emerald-100 px-1 py-0.5 rounded font-bold">JUST CROSSED</span>}
                        {r.cross === 'DOWN' && <span className="ml-1 text-[9px] bg-red-900 text-red-100 px-1 py-0.5 rounded font-bold">JUST BROKE</span>}
                      </td>
                      <td className={`p-2 text-right tabular-nums text-xs ${r.rsi == null ? 'text-gray-600' : r.rsi >= 70 ? 'text-amber-300' : r.rsi <= 30 ? 'text-sky-300' : 'text-gray-300'}`}>{r.rsi ?? '—'}</td>
                      <td className={`p-2 text-right tabular-nums text-xs ${tone(r.vs_vwap)}`}>{r.traded ? pct(r.vs_vwap, 2) : '—'}</td>
                      <td className={`p-2 text-right tabular-nums text-xs ${r.pace != null && r.pace >= 2 ? 'text-amber-300 font-bold' : 'text-gray-300'}`}>{r.pace != null ? `${r.pace.toFixed(1)}×` : '—'}</td>
                      <td className="p-2 whitespace-nowrap text-xs">
                        <span className="tabular-nums text-gray-300">{r.usual_range != null ? `${r.usual_range.toFixed(1)}%` : '—'}</span>
                        {r.usual_range != null && (r.room
                          ? <span className="ml-1.5 text-[9px] border border-emerald-700 text-emerald-300 px-1 py-0.5 rounded">ROOM</span>
                          : <span className="ml-1.5 text-[9px] border border-gray-600 text-gray-500 px-1 py-0.5 rounded">TOO CALM</span>)}
                      </td>
                      <td className="p-2 text-right whitespace-nowrap text-xs">
                        <span className="tabular-nums text-gray-300">{r.dip_level ?? '—'}</span>
                        {r.traded && r.to_dip != null && (r.to_dip <= 0
                          ? <span className="ml-1.5 text-[9px] bg-orange-600 text-white px-1 py-0.5 rounded font-bold">THERE NOW</span>
                          : <span className="ml-1.5 text-[10px] text-gray-500">{r.to_dip.toFixed(1)}% away</span>)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="mt-2 grid gap-x-6 gap-y-1 text-[11px] text-gray-500 md:grid-cols-2">
              <div><b className="text-gray-400">Trend</b> — EMA 9 vs EMA 21 on {data.rules.bar_min}-minute bars (the video&apos;s rule). ▲ = fast average above the slow one.</div>
              <div><b className="text-gray-400">RSI</b> — above 70 = already stretched up. Below 30 = stretched down.</div>
              <div><b className="text-gray-400">Vs avg price</b> — above today&apos;s average traded price = buyers are paying up.</div>
              <div><b className="text-gray-400">Activity</b> — money traded so far vs usual by this time. 2× or more = unusual interest.</div>
              <div><b className="text-gray-400">Usual move</b> — its normal day range. Under {data.rules.room_pct}% cannot cover the {data.rules.round_trip_pct}% cost.</div>
              <div><b className="text-gray-400">Dip buy at</b> — {data.rules.dip_pct}% below yesterday&apos;s close. The Dip buyer buys there.</div>
            </div>
          </section>
        </>
      )}

      {active && <FullAnalysisModal apiUrl={API_URL} ticker={active} onClose={() => setActive(null)} />}
    </main>
  );
}
