'use client';

/**
 * /robot — the Robot Trader.
 *
 * A paper account (pretend money, real DSE prices) that follows the app's own
 * advice with nobody touching it: it buys from the Buy Radar list at the
 * closing call (the last half hour of trading) and sells by the sell plan. The page shows everything —
 * the money, what it holds and why, every closed trade, and a plain-words diary.
 *
 * Reads /api/robot (src/paper_robot.py). The robot trades on the server after
 * each price scrape; this page only looks.
 */

import { Fragment, useEffect, useMemo, useState } from 'react';
import axios from 'axios';
import Link from 'next/link';
import { Bot, RefreshCw, ChevronDown, ChevronRight, Zap } from 'lucide-react';
import FullAnalysisModal from '../components/FullAnalysisModal';
import { niceDate } from '../components/sellPlan';

const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

type Light = 'GREEN' | 'AMBER' | 'RED';

interface Position {
  id: number; ticker: string; sector: string | null; setup: string; tag: string;
  qty: number; buy_price: number; buy_date: string; buy_time: string | null; buy_cost: number;
  price: number; day_pct: number | null; value: number; pnl: number; pnl_pct: number;
  stop: number | null; target: number | null; hold_until: string | null;
  sessions_held: number; sessions_left: number | null; extended: number;
  plan_status: 'HOLD' | 'SELL' | 'DECIDE' | 'TARGET'; plan_label: string; plan_reason: string;
  sellable: boolean; adjusted: boolean;
  list_pos: number | null; list_size: number | null; score: number | null; win_pct: number | null;
  why: string[]; caution: string | null;
}

interface Trade {
  id: number; ticker: string; setup: string; qty: number;
  buy_price: number; buy_date: string; sell_price: number; sell_date: string;
  buy_cost: number; proceeds: number; pnl: number; pnl_pct: number;
  sessions_held: number | null; sell_code: string | null; sell_label: string; sell_reason: string;
  list_pos: number | null; score: number | null; why: string[];
}

interface CurvePoint {
  date: string; light: Light | null; equity: number; cash: number; holdings: number;
  n: number; market: number | null; final: boolean;
}

interface DiaryRow { id: number; date: string; time: string | null; kind: string; ticker: string | null; text: string; pnl: number | null }

interface NextMove {
  when: string; live: boolean; done_today: boolean; light: Light | null; note: string | null;
  buys: { ticker: string; qty: number; price: number; cost: number; pos: number; setup: string | null }[];
  skips: { ticker: string; why: string }[];
  left: string[];
  sells: { ticker: string; label: string; why: string }[];
  watch: { ticker: string; text: string }[];
}

interface RobotResponse {
  as_of: string | null; is_final: boolean; live: boolean; light: Light | null;
  account: {
    start_cash: number; started_on: string; cash: number; holdings: number; equity: number;
    pnl: number; pnl_pct: number; realized: number; unrealized: number; fees: number;
    market_pct: number | null; days: number; slots_used: number;
  };
  stats: {
    closed: number; wins: number; losses: number; win_rate: number | null;
    avg_win_pct: number | null; avg_loss_pct: number | null; avg_sessions: number | null;
    best: { ticker: string; pnl_pct: number; pnl: number } | null;
    worst: { ticker: string; pnl_pct: number; pnl: number } | null;
  };
  positions: Position[]; trades: Trade[]; curve: CurvePoint[]; diary: DiaryRow[]; next: NextMove;
  rules: {
    slots: number; max_new_per_day: number; max_per_sector: number; fee_pct: number; round_trip_pct: number;
    hold_sessions: number; hold_max: number; stop_pct: number; red_run: number; stretch_pct: number;
    closing_call?: string; window?: string;
  };
  expect: {
    win: number | null; avg: number | null; avg_win: number | null; avg_loss: number | null;
    cagr: number | null; max_dd: number | null; period: string | null;
  };
}

const LIGHT_DOT: Record<Light, string> = { GREEN: 'bg-emerald-500', AMBER: 'bg-amber-500', RED: 'bg-red-500' };
const LIGHT_EMOJI: Record<Light, string> = { GREEN: '🟢', AMBER: '🟡', RED: '🔴' };
const SETUP_LABEL: Record<string, string> = { COIL: '🌀 Coil', REBOUND: '↩ Rebound', MOMENTUM: '⚡ Momentum', OTHER: 'Mixed' };

const tk = (v: number | null | undefined) => (v == null ? '—' : `${Math.round(v).toLocaleString()} Tk`);
const signedTk = (v: number | null | undefined) =>
  v == null ? '—' : `${v >= 0 ? '+' : '−'}${Math.abs(Math.round(v)).toLocaleString()} Tk`;
const pct = (v: number | null | undefined, d = 1) => (v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(d)}%`);
const tone = (v: number | null | undefined) =>
  v == null ? 'text-gray-500' : v > 0 ? 'text-emerald-400' : v < 0 ? 'text-red-400' : 'text-gray-300';

/** "2018-01-01 .. 2026-10-18" -> "2018–2026". */
const testYears = (p: string | null) => {
  const y = p?.match(/\d{4}/g) ?? [];
  return y.length >= 2 ? `${y[0]}–${y[y.length - 1]}` : '2018–2026';
};

function planBadge(p: Position): { text: string; cls: string } {
  if (p.plan_status === 'SELL') return { text: p.sellable ? 'SELLING NEXT' : 'SELL · WAIT T+2', cls: 'bg-red-900/60 text-red-200 border-red-700' };
  if (p.plan_status === 'DECIDE') return { text: 'DECIDES TODAY', cls: 'bg-amber-900/60 text-amber-200 border-amber-700' };
  if (p.plan_status === 'TARGET') return { text: 'TARGET PASSED', cls: 'bg-yellow-900/60 text-yellow-200 border-yellow-700' };
  if (!p.sellable) return { text: 'NEW · T+2', cls: 'bg-sky-900/60 text-sky-200 border-sky-700' };
  return { text: 'HOLD', cls: 'bg-emerald-900/50 text-emerald-200 border-emerald-700' };
}

/** Robot worth vs the average DSE stock, both starting from the same money. */
function EquityChart({ curve, start }: { curve: CurvePoint[]; start: number }) {
  if (curve.length < 2) {
    return (
      <div className="h-40 flex items-center justify-center text-sm text-gray-500 text-center px-4">
        The chart starts after the robot&apos;s second market day.
      </div>
    );
  }
  const W = 800, H = 220, L = 58, R = 12, T = 12, B = 24;
  const m0 = curve.find((c) => c.market != null)?.market ?? null;
  const robot = curve.map((c) => c.equity);
  const market = curve.map((c) => (m0 && c.market != null ? (start * c.market) / m0 : null));
  const all = [...robot, ...market.filter((v): v is number => v != null), start];
  let lo = Math.min(...all), hi = Math.max(...all);
  const padY = Math.max((hi - lo) * 0.12, start * 0.005);
  lo -= padY; hi += padY;
  const x = (i: number) => L + (i / (curve.length - 1)) * (W - L - R);
  const y = (v: number) => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);
  const line = (vals: (number | null)[]) =>
    vals.map((v, i) => (v == null ? null : `${x(i).toFixed(1)},${y(v).toFixed(1)}`)).filter(Boolean).join(' ');
  const last = curve.length - 1;
  const up = robot[last] >= start;
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-auto" role="img" aria-label="Robot worth over time">
      {[hi - padY, start, lo + padY].map((v, i) => {
        // The high/low guide lines are dropped when they would sit on the start line.
        if (v !== start && Math.abs(y(v) - y(start)) < 16) return null;
        return (
          <g key={i}>
            <line x1={L} x2={W - R} y1={y(v)} y2={y(v)} stroke="#374151" strokeWidth={1} strokeDasharray={v === start ? '0' : '3 4'} />
            <text x={L - 6} y={y(v) + 4} textAnchor="end" fontSize={11} fill={v === start ? '#9ca3af' : '#6b7280'}>
              {Math.round(v).toLocaleString()}
            </text>
          </g>
        );
      })}
      <polyline points={line(market)} fill="none" stroke="#9ca3af" strokeWidth={1.5} strokeDasharray="5 4" />
      <polyline points={line(robot)} fill="none" stroke={up ? '#34d399' : '#f87171'} strokeWidth={2.5} />
      {curve.map((c, i) => (
        <g key={c.date}>
          <rect x={x(i) - 3} y={H - 8} width={6} height={5} rx={1}
            fill={c.light === 'GREEN' ? '#10b981' : c.light === 'AMBER' ? '#f59e0b' : c.light === 'RED' ? '#ef4444' : '#4b5563'} />
          <circle cx={x(i)} cy={y(c.equity)} r={curve.length > 60 ? 0 : 3} fill={up ? '#34d399' : '#f87171'} />
          <rect x={x(i) - (W - L - R) / (curve.length - 1) / 2} y={T} width={(W - L - R) / (curve.length - 1)} height={H - T - B} fill="transparent">
            <title>{`${niceDate(c.date)} — worth ${Math.round(c.equity).toLocaleString()} Tk · cash ${Math.round(c.cash).toLocaleString()} · ${c.n} stocks${c.light ? ` · light ${c.light}` : ''}`}</title>
          </rect>
        </g>
      ))}
      <text x={L} y={H - 12} fontSize={11} fill="#6b7280">{niceDate(curve[0].date)}</text>
      <text x={W - R} y={H - 12} fontSize={11} fill="#6b7280" textAnchor="end">{niceDate(curve[last].date)}</text>
    </svg>
  );
}

function Tile({ label, value, sub, valueCls = 'text-gray-100' }: { label: string; value: string; sub?: React.ReactNode; valueCls?: string }) {
  return (
    <div className="bg-gray-800/50 border border-gray-700 rounded-lg p-3">
      <div className="text-[11px] text-gray-500 uppercase tracking-wide">{label}</div>
      <div className={`text-xl font-bold tabular-nums mt-0.5 ${valueCls}`}>{value}</div>
      {sub && <div className="text-[11px] text-gray-400 mt-0.5">{sub}</div>}
    </div>
  );
}

const DIARY_UI: Record<string, { label: string; cls: string }> = {
  BUY: { label: 'BUY', cls: 'bg-emerald-700 text-white' },
  SELL: { label: 'SELL', cls: 'bg-rose-700 text-white' },
  SKIP: { label: 'SKIP', cls: 'bg-gray-600 text-gray-100' },
  WAIT: { label: 'WAIT', cls: 'bg-amber-700 text-white' },
  NOTE: { label: 'NOTE', cls: 'bg-gray-700 text-gray-200' },
  START: { label: 'START', cls: 'bg-cyan-700 text-white' },
};

export default function RobotPage() {
  const [data, setData] = useState<RobotResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<number | null>(null);
  const [openTrade, setOpenTrade] = useState<number | null>(null);
  const [active, setActive] = useState<string | null>(null);
  const [allDiary, setAllDiary] = useState(false);
  const [allTrades, setAllTrades] = useState(false);

  const load = async (silent: boolean) => {
    try {
      const res = await axios.get<RobotResponse>(`${API_URL}/api/robot`);
      setData(res.data);
      if (!silent) setError(null);
    } catch {
      if (!silent) setError('Could not load the robot.');
    } finally {
      if (!silent) setLoading(false);
    }
  };
  const refresh = () => { setLoading(true); setError(null); void load(false); };

  useEffect(() => {
    void load(false);
    const id = setInterval(() => void load(true), 60000);
    return () => clearInterval(id);
  }, []);

  const a = data?.account;
  const s = data?.stats;
  const nx = data?.next;
  const r = data?.rules;
  const call = r?.closing_call ?? '1:50 PM';          // DSE's hours change; the server says when

  const diaryDays = useMemo(() => {
    // Newest day first; inside a day, in the order things happened.
    const groups: { date: string; rows: DiaryRow[] }[] = [];
    for (const row of data?.diary ?? []) {
      const g = groups[groups.length - 1];
      if (g && g.date === row.date) g.rows.unshift(row);
      else groups.push({ date: row.date, rows: [row] });
    }
    return groups;
  }, [data]);
  const lightByDay = useMemo(() => {
    const m = new Map<string, Light | null>();
    for (const c of data?.curve ?? []) m.set(c.date, c.light);
    return m;
  }, [data]);
  const shownDays = allDiary ? diaryDays : diaryDays.slice(0, 10);
  const ahead = a && a.market_pct != null ? a.pnl_pct - a.market_pct : null;

  return (
    <main className="min-h-screen bg-gray-900 text-gray-100 p-4 md:p-8">
      <header className="mb-5 flex flex-col md:flex-row justify-between items-start md:items-center border-b border-gray-700 pb-4 gap-4">
        <div>
          <h1 className="text-3xl font-bold text-cyan-300 flex items-center gap-2">
            <Bot className="w-8 h-8" /> Robot Trader
          </h1>
          <p className="text-gray-500 text-sm">
            Pretend money, real prices. It follows this app&apos;s own rules by itself — watch what they do.
          </p>
        </div>
        <div className="flex gap-3 flex-wrap items-center text-sm">
          {data?.as_of && (
            <span className="text-gray-500">
              prices as of {niceDate(data.as_of)}
              {data.live && (
                <span className="ml-2 text-[10px] bg-red-600 text-white px-1.5 py-0.5 rounded font-bold align-middle"
                  title="Market is open — prices and the robot's worth are still moving.">LIVE</span>
              )}
            </span>
          )}
          <button onClick={refresh} className="bg-blue-600 hover:bg-blue-700 px-3 py-1.5 rounded flex items-center gap-2 transition">
            <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} /> Refresh
          </button>
        </div>
      </header>

      {error && <div className="mb-4 bg-red-950/40 border border-red-700 rounded p-3 text-sm text-red-300">{error}</div>}
      {loading && !data && <div className="text-gray-500 text-sm">Waking the robot…</div>}

      {data && a && s && nx && r && (
        <>
          {/* 1 — THE MONEY */}
          <section className="mb-5 grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
            <Tile label="Worth now" value={tk(a.equity)} valueCls={a.pnl >= 0 ? 'text-emerald-300' : 'text-red-300'}
              sub={<>started with {tk(a.start_cash)} on {niceDate(a.started_on)}</>} />
            <Tile label="Profit so far" value={signedTk(a.pnl)} valueCls={tone(a.pnl)}
              sub={<><span className={tone(a.pnl_pct)}>{pct(a.pnl_pct, 2)}</span> · sold {signedTk(a.realized)} · held {signedTk(a.unrealized)}</>} />
            <Tile label="Cash" value={tk(a.cash)} sub={<>{a.equity > 0 ? Math.round((a.cash / a.equity) * 100) : 0}% of its worth</>} />
            <Tile label="In shares" value={tk(a.holdings)} sub={<>{a.slots_used} of {r.slots} slots used</>} />
            <Tile label="Trades finished" value={`${s.closed}`}
              sub={s.closed > 0
                ? <>{s.wins} won · {s.losses} lost · <b className="text-gray-200">{s.win_rate?.toFixed(0)}%</b> won</>
                : <>none sold yet</>} />
            <Tile label="Costs paid" value={tk(a.fees)} sub={<>{r.fee_pct}% on every buy and sell</>} />
          </section>

          {/* 2 — NEXT MOVE */}
          <section className="mb-5 border border-cyan-700/60 bg-cyan-950/20 rounded-lg p-4">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-lg font-bold text-cyan-200">Next decision: {nx.when}</span>
              {nx.light && (
                <span className="text-xs text-gray-300 flex items-center gap-1.5">
                  <span className={`w-2.5 h-2.5 rounded-full ${LIGHT_DOT[nx.light]}`} /> market light {nx.light}
                </span>
              )}
            </div>
            <div className="text-[11px] text-gray-500 mt-0.5">
              {nx.done_today ? 'Done for today. It still checks every stop until the close.'
                : nx.live ? `What it would do if the ${call} prices look like they do now. It can still change.`
                : `Based on the last close. The real decision uses the prices at ${call}.`}
            </div>
            <div className="mt-3 grid gap-3 md:grid-cols-2 text-sm">
              <div>
                <div className="text-xs font-bold text-emerald-300 mb-1">WOULD BUY</div>
                {nx.buys.length > 0 ? (
                  <ul className="space-y-1">
                    {nx.buys.map((b) => (
                      <li key={b.ticker} className="flex flex-wrap items-baseline gap-x-2">
                        <button onClick={() => setActive(b.ticker)} className="font-bold text-emerald-300 hover:underline">{b.ticker}</button>
                        <span className="text-gray-300">{b.qty} × {b.price} = {tk(b.cost)}</span>
                        <span className="text-[11px] text-gray-500">#{b.pos} on the list</span>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <div className="text-gray-400 text-xs">{nx.note ?? 'Nothing.'}</div>
                )}
                {nx.buys.length > 0 && nx.note && <div className="text-gray-400 text-xs mt-1">{nx.note}</div>}
                {nx.skips.length > 0 && (
                  <div className="text-[11px] text-gray-500 mt-2">
                    Would skip: {nx.skips.map((k) => `${k.ticker} (${k.why})`).join(' · ')}
                  </div>
                )}
                {nx.left.length > 0 && (
                  <div className="text-[11px] text-gray-500 mt-1">
                    Not reached ({r.max_new_per_day} buys a day, {r.slots} slots): {nx.left.join(', ')}
                  </div>
                )}
              </div>
              <div>
                <div className="text-xs font-bold text-rose-300 mb-1">WOULD SELL</div>
                {nx.sells.length > 0 ? (
                  <ul className="space-y-1">
                    {nx.sells.map((x) => (
                      <li key={x.ticker}>
                        <b className="text-rose-300">{x.ticker}</b> <span className="text-gray-300">— {x.label.toLowerCase()}</span>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <div className="text-gray-400 text-xs">Nothing. Every holding is inside its plan.</div>
                )}
                {nx.watch.map((w) => (
                  <div key={w.ticker} className="text-[11px] text-amber-300 mt-1">👀 {w.ticker}: {w.text}</div>
                ))}
              </div>
            </div>
          </section>

          {/* 3 — THE CURVE */}
          <section className="mb-6 bg-gray-800/40 border border-gray-700 rounded-lg p-4">
            <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
              <div className="font-bold text-gray-200">Worth over time</div>
              <div className="flex flex-wrap items-center gap-3 text-[11px] text-gray-400">
                <span className="flex items-center gap-1"><span className="w-4 h-0.5 bg-emerald-400 inline-block" /> Robot <b className={tone(a.pnl_pct)}>{pct(a.pnl_pct, 2)}</b></span>
                <span className="flex items-center gap-1"><span className="w-4 border-t border-dashed border-gray-400 inline-block" /> Average DSE stock <b className={tone(a.market_pct)}>{pct(a.market_pct, 2)}</b></span>
                {ahead != null && a.days >= 2 && (
                  <span className={ahead >= 0 ? 'text-emerald-300' : 'text-red-300'}>
                    {ahead >= 0 ? 'ahead' : 'behind'} by {Math.abs(ahead).toFixed(2)} points
                  </span>
                )}
              </div>
            </div>
            <EquityChart curve={data.curve} start={a.start_cash} />
            <div className="text-[10px] text-gray-600 mt-1">
              Small squares = the market light each day. &quot;Average DSE stock&quot; = the same money spread over every stock, no costs.
            </div>
          </section>

          {/* 4 — HOLDINGS */}
          <section className="mb-6">
            <h2 className="text-lg font-bold text-gray-200 mb-2">Holding now <span className="text-gray-500 font-normal text-sm">({data.positions.length})</span></h2>
            {data.positions.length === 0 ? (
              <div className="bg-gray-800/40 border border-gray-700 rounded-lg p-5 text-sm text-gray-400">
                Nothing yet — all {tk(a.cash)} is in cash. It buys at the next {call} closing call on a 🟢 day.
              </div>
            ) : (
              <div className="overflow-x-auto bg-gray-800/40 border border-gray-700 rounded-lg">
                <table className="text-left text-sm min-w-[980px] w-full">
                  <thead>
                    <tr className="text-gray-500 text-xs border-b border-gray-700">
                      <th className="p-2 pl-3">STOCK</th>
                      <th className="p-2">BOUGHT</th>
                      <th className="p-2 text-right">PAID</th>
                      <th className="p-2 text-right">PRICE NOW</th>
                      <th className="p-2 text-right">WORTH</th>
                      <th className="p-2 text-right">PROFIT</th>
                      <th className="p-2 text-right" title="Sells if the price falls to this">STOP</th>
                      <th className="p-2 text-right" title="After a close above this, sells on the first down day">TARGET</th>
                      <th className="p-2" title="Sells on this date unless the stock is still strong">SELL DATE</th>
                      <th className="p-2">PLAN</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.positions.map((p) => {
                      const badge = planBadge(p);
                      const isOpen = open === p.id;
                      return (
                        <Fragment key={p.id}>
                          <tr onClick={() => setOpen(isOpen ? null : p.id)}
                            className="border-b border-gray-700/50 hover:bg-cyan-900/10 transition cursor-pointer">
                            <td className="p-2 pl-3 whitespace-nowrap">
                              <div className="flex items-center gap-1 font-bold text-emerald-300">
                                {isOpen ? <ChevronDown className="w-3.5 h-3.5 text-gray-500" /> : <ChevronRight className="w-3.5 h-3.5 text-gray-500" />}
                                {p.ticker}
                              </div>
                              <div className="text-[10px] text-gray-500 pl-4">{SETUP_LABEL[p.setup] ?? p.setup} · {p.sector || '—'}</div>
                            </td>
                            <td className="p-2 whitespace-nowrap">
                              <div className="text-gray-200">{niceDate(p.buy_date)}</div>
                              <div className="text-[10px] text-gray-500">{p.qty} × {p.buy_price}</div>
                            </td>
                            <td className="p-2 text-right tabular-nums text-gray-300">{tk(p.buy_cost)}</td>
                            <td className="p-2 text-right whitespace-nowrap">
                              <span className="font-bold text-gray-100">{p.price}</span>
                              <div className={`text-[10px] ${tone(p.day_pct)}`}>{pct(p.day_pct)} today</div>
                            </td>
                            <td className="p-2 text-right tabular-nums text-gray-200">{tk(p.value)}</td>
                            <td className={`p-2 text-right tabular-nums whitespace-nowrap ${tone(p.pnl)}`}>
                              <b>{signedTk(p.pnl)}</b>
                              <div className="text-[10px]">{pct(p.pnl_pct)}</div>
                            </td>
                            <td className="p-2 text-right tabular-nums text-red-300">{p.stop ?? '—'}</td>
                            <td className="p-2 text-right tabular-nums text-yellow-200">{p.target ?? '—'}</td>
                            <td className="p-2 whitespace-nowrap">
                              <div className="text-gray-200">{niceDate(p.hold_until)}</div>
                              <div className="text-[10px] text-gray-500">
                                {p.sessions_left != null ? `${p.sessions_left} sessions left` : ''}{p.extended > 0 ? ` · moved ${p.extended}×` : ''}
                              </div>
                            </td>
                            <td className="p-2">
                              <span className={`text-[10px] border px-1.5 py-0.5 rounded font-bold whitespace-nowrap ${badge.cls}`}>{badge.text}</span>
                            </td>
                          </tr>
                          {isOpen && (
                            <tr className="border-b border-gray-700/50 bg-gray-900/40">
                              <td colSpan={10} className="p-3 pl-7 text-xs text-gray-300">
                                <div className="grid gap-3 md:grid-cols-2">
                                  <div>
                                    <div className="font-bold text-gray-200 mb-1">Why it bought</div>
                                    <div className="text-gray-400 mb-1">
                                      #{p.list_pos ?? '—'} of {p.list_size ?? '—'} on the buy list that day · score {p.score?.toFixed(0) ?? '—'} · win chance {p.win_pct?.toFixed(0) ?? '—'}%
                                    </div>
                                    <ul className="space-y-0.5">
                                      {p.why.map((w) => <li key={w}>• {w}</li>)}
                                      {p.caution && <li className="text-amber-400">⚠ {p.caution}</li>}
                                    </ul>
                                  </div>
                                  <div>
                                    <div className="font-bold text-gray-200 mb-1">The plan now</div>
                                    <p>{p.plan_reason || '—'}</p>
                                    <p className="text-gray-500 mt-1">
                                      Held {p.sessions_held} session{p.sessions_held === 1 ? '' : 's'}
                                      {p.tag === 'REVERSAL' ? ' · reversal plan (shorter hold, −10% stop, +25% target)' : ''}
                                      {p.adjusted ? ' · share count adjusted for a bonus/split' : ''}
                                    </p>
                                    <button onClick={(e) => { e.stopPropagation(); setActive(p.ticker); }}
                                      className="mt-2 text-cyan-300 underline hover:text-cyan-200">Open the full analysis</button>
                                  </div>
                                </div>
                              </td>
                            </tr>
                          )}
                        </Fragment>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
            <div className="text-[11px] text-gray-600 mt-1">Click a row to see why it bought and what the plan says. Profit is after the buying cost; selling costs another {r.fee_pct}%.</div>
          </section>

          {/* 5 — CLOSED TRADES */}
          <section className="mb-6">
            <h2 className="text-lg font-bold text-gray-200 mb-2">
              Sold <span className="text-gray-500 font-normal text-sm">({data.trades.length})</span>
              {s.closed > 0 && (
                <span className="ml-3 text-xs font-normal text-gray-400">
                  average win <b className="text-emerald-300">{pct(s.avg_win_pct)}</b> · average loss <b className="text-red-300">{pct(s.avg_loss_pct)}</b>
                  {s.avg_sessions != null && <> · held {s.avg_sessions} sessions on average</>}
                </span>
              )}
            </h2>
            {data.trades.length === 0 ? (
              <div className="bg-gray-800/40 border border-gray-700 rounded-lg p-5 text-sm text-gray-400">
                Nothing sold yet. It holds each stock about {r.hold_sessions} trading days (~6 weeks), so the first sales take a while.
              </div>
            ) : (
              <div className="overflow-x-auto bg-gray-800/40 border border-gray-700 rounded-lg">
                <table className="text-left text-sm min-w-[820px] w-full">
                  <thead>
                    <tr className="text-gray-500 text-xs border-b border-gray-700">
                      <th className="p-2 pl-3">STOCK</th>
                      <th className="p-2">BOUGHT</th>
                      <th className="p-2">SOLD</th>
                      <th className="p-2 text-right">HELD</th>
                      <th className="p-2 text-right">PAID</th>
                      <th className="p-2 text-right">GOT BACK</th>
                      <th className="p-2 text-right">PROFIT</th>
                      <th className="p-2">WHY IT SOLD</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(allTrades ? data.trades : data.trades.slice(0, 15)).map((t) => {
                      const isOpen = openTrade === t.id;
                      return (
                        <Fragment key={t.id}>
                          <tr onClick={() => setOpenTrade(isOpen ? null : t.id)}
                            className="border-b border-gray-700/50 hover:bg-cyan-900/10 transition cursor-pointer">
                            <td className="p-2 pl-3 whitespace-nowrap">
                              <div className="flex items-center gap-1 font-bold text-gray-100">
                                {isOpen ? <ChevronDown className="w-3.5 h-3.5 text-gray-500" /> : <ChevronRight className="w-3.5 h-3.5 text-gray-500" />}
                                {t.ticker}
                              </div>
                              <div className="text-[10px] text-gray-500 pl-4">{SETUP_LABEL[t.setup] ?? t.setup}</div>
                            </td>
                            <td className="p-2 whitespace-nowrap">
                              <div className="text-gray-200">{niceDate(t.buy_date)}</div>
                              <div className="text-[10px] text-gray-500">{t.qty} × {t.buy_price}</div>
                            </td>
                            <td className="p-2 whitespace-nowrap">
                              <div className="text-gray-200">{niceDate(t.sell_date)}</div>
                              <div className="text-[10px] text-gray-500">at {t.sell_price}</div>
                            </td>
                            <td className="p-2 text-right tabular-nums text-gray-300">{t.sessions_held ?? '—'}</td>
                            <td className="p-2 text-right tabular-nums text-gray-300">{tk(t.buy_cost)}</td>
                            <td className="p-2 text-right tabular-nums text-gray-300">{tk(t.proceeds)}</td>
                            <td className={`p-2 text-right tabular-nums whitespace-nowrap ${tone(t.pnl)}`}>
                              <b>{signedTk(t.pnl)}</b>
                              <div className="text-[10px]">{pct(t.pnl_pct)}</div>
                            </td>
                            <td className="p-2 text-xs text-gray-300">{t.sell_label}</td>
                          </tr>
                          {isOpen && (
                            <tr className="border-b border-gray-700/50 bg-gray-900/40">
                              <td colSpan={8} className="p-3 pl-7 text-xs text-gray-300">
                                <p><b className="text-gray-200">Why it sold:</b> {t.sell_reason || t.sell_label}</p>
                                {t.why.length > 0 && (
                                  <p className="mt-1 text-gray-400">
                                    <b className="text-gray-300">Why it bought:</b> #{t.list_pos ?? '—'} on the list, score {t.score?.toFixed(0) ?? '—'} — {t.why.join(' · ')}
                                  </p>
                                )}
                              </td>
                            </tr>
                          )}
                        </Fragment>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
            {!allTrades && data.trades.length > 15 && (
              <button onClick={() => setAllTrades(true)} className="mt-2 text-xs text-cyan-300 underline hover:text-cyan-200">
                Show all {data.trades.length}
              </button>
            )}
          </section>

          {/* 6 — DIARY + RULES */}
          <section className="mb-6 grid gap-4 lg:grid-cols-3">
            <div className="lg:col-span-2">
              <h2 className="text-lg font-bold text-gray-200 mb-2">Diary — what it did, and why</h2>
              <div className="bg-gray-800/40 border border-gray-700 rounded-lg divide-y divide-gray-700/60">
                {shownDays.map((d) => {
                  const li = lightByDay.get(d.date) ?? null;
                  return (
                    <div key={d.date} className="p-3">
                      <div className="flex items-center gap-2 text-xs font-bold text-gray-300 mb-1.5">
                        {niceDate(d.date)}
                        {li && <span title={`market light ${li}`}>{LIGHT_EMOJI[li]}</span>}
                      </div>
                      <ul className="space-y-1.5">
                        {d.rows.map((row) => {
                          const ui = DIARY_UI[row.kind] ?? DIARY_UI.NOTE;
                          const sellCls = row.kind === 'SELL' && row.pnl != null
                            ? (row.pnl >= 0 ? 'bg-emerald-700 text-white' : 'bg-rose-700 text-white') : ui.cls;
                          return (
                            <li key={row.id} className="flex items-start gap-2 text-xs">
                              <span className="text-gray-600 w-10 shrink-0 tabular-nums">{row.time ?? ''}</span>
                              <span className={`text-[9px] px-1.5 py-0.5 rounded font-bold shrink-0 w-11 text-center ${sellCls}`}>{ui.label}</span>
                              <span className={row.kind === 'SKIP' || row.kind === 'NOTE' ? 'text-gray-400' : 'text-gray-200'}>{row.text}</span>
                            </li>
                          );
                        })}
                      </ul>
                    </div>
                  );
                })}
                {diaryDays.length === 0 && <div className="p-4 text-sm text-gray-500">Nothing written yet.</div>}
              </div>
              {diaryDays.length > shownDays.length && (
                <button onClick={() => setAllDiary(true)} className="mt-2 text-xs text-cyan-300 underline hover:text-cyan-200">
                  Show all {diaryDays.length} days
                </button>
              )}
            </div>

            <div className="space-y-4">
              <div className="bg-gray-800/40 border border-gray-700 rounded-lg p-4 text-sm">
                <div className="font-bold text-gray-200 mb-2">How the robot thinks</div>
                <ul className="space-y-1.5 text-gray-300 text-xs leading-relaxed">
                  <li>🕐 <b>Decides once a day</b>, at the {call} closing call. It checks every stop all day.</li>
                  <li>🟢 <b>Buys only on green days</b>, from the Buy Radar list, top first.</li>
                  <li>⚖️ <b>{r.slots} equal slots</b> — each buy is 1/{r.slots} of its worth.</li>
                  <li>⏳ <b>Holds about {r.hold_sessions} trading days.</b> Still strong on that day? It gets 5 more (max {r.hold_max}).</li>
                  <li>🛑 <b>Sells at the stop</b> (−{r.stop_pct}%), on the sell date, on the first down day after passing its target, or after {r.red_run} red days in a row.</li>
                  <li>⏱ <b>T+2:</b> it cannot sell for 2 days after a buy, like you.</li>
                  <li>💸 <b>Pays {r.fee_pct}% each way</b> ({r.round_trip_pct}% a round trip) — commission plus slippage.</li>
                  <li>🧪 <b>No real orders.</b> Prices are real; the money is not.</li>
                </ul>
                <div className="mt-3 text-[11px] text-gray-500 leading-relaxed">
                  Two safety rules are the robot&apos;s own, not from the backtest: at most {r.max_new_per_day} new buys a day
                  and at most {r.max_per_sector} stocks in one sector.
                </div>
              </div>

              <Link href="/netting" className="block bg-orange-950/20 border border-orange-700/60 hover:border-orange-500 rounded-lg p-4 text-sm transition">
                <div className="font-bold text-orange-200 flex items-center gap-1.5"><Zap className="w-4 h-4" /> Day-trade robots</div>
                <div className="text-xs text-gray-400 mt-1 leading-relaxed">
                  Two more robots buy and sell the 28 scrip-netting stocks inside one day, watching prices every 30 seconds. See them on the Scrip Netting page →
                </div>
              </Link>

              <div className="bg-gray-800/40 border border-gray-700 rounded-lg p-4 text-sm">
                <div className="font-bold text-gray-200 mb-2">What to expect <span className="text-gray-500 font-normal text-xs">— from the {testYears(data.expect.period)} test</span></div>
                <ul className="space-y-1.5 text-gray-300 text-xs leading-relaxed">
                  <li>• <b>About half its trades will lose.</b> That is normal{data.expect.win != null ? <> ({data.expect.win.toFixed(0)}% won in the test)</> : null}.</li>
                  <li>• Winners were bigger than losers: <b className="text-emerald-300">{pct(data.expect.avg_win, 0)}</b> vs <b className="text-red-300">{pct(data.expect.avg_loss, 0)}</b>.</li>
                  <li>• Per trade: <b>{pct(data.expect.avg)}</b> after costs.</li>
                  <li>• A {r.slots}-slot account like this one: about <b>{pct(data.expect.cagr)}</b> a year, with a worst fall of <b className="text-red-300">{data.expect.max_dd != null ? `${data.expect.max_dd.toFixed(0)}%` : '—'}</b>.</li>
                  <li>• Some whole years lost money. Judge it over many months, not days.</li>
                </ul>
              </div>
            </div>
          </section>
        </>
      )}

      {active && <FullAnalysisModal apiUrl={API_URL} ticker={active} onClose={() => setActive(null)} />}
    </main>
  );
}
