import { redirect } from 'next/navigation';

/**
 * /momentum — retired. Momentum is now a filter on the Buy Radar: one ranked buy
 * list replaced the three separate menus (see docs/BUY_RADAR.md for the audit).
 * Old links and bookmarks land on the matching filter.
 */
export default function MomentumRedirect() {
  redirect('/radar?setup=MOMENTUM');
}
