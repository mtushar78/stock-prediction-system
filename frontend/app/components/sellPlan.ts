import { SellPlan } from '../types';

/** "2027-01-12" -> "Tue 12 Jan" (adds the year when it is not this year). */
export function niceDate(d?: string | null): string {
  if (!d) return '—';
  const [y, m, day] = d.slice(0, 10).split('-').map(Number);
  if (!y || !m || !day) return d;
  const dt = new Date(Date.UTC(y, m - 1, day));
  const wd = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'][dt.getUTCDay()];
  const mon = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][m - 1];
  const base = `${wd} ${day} ${mon}`;
  return y === new Date().getFullYear() ? base : `${base} '${String(y).slice(2)}`;
}

/** Tailwind text colour for a plan's status label. */
export function planColor(plan?: SellPlan | null): string {
  if (!plan) return 'text-gray-400';
  if (plan.status === 'SELL') return plan.fresh ? 'text-red-400' : 'text-orange-400';
  if (plan.status === 'DECIDE') return 'text-amber-300';
  if (plan.status === 'TARGET') return 'text-yellow-300';
  return 'text-green-400';
}

/** Today in Dhaka as YYYY-MM-DD (the server checks dates against Dhaka time). */
export function todayDhaka(): string {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Dhaka' }).format(new Date());
}

export function addDays(d: string, n: number): string {
  const [y, m, day] = d.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, day + n));
  return dt.toISOString().slice(0, 10);
}
