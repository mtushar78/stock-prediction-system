'use client';

import { useState, useEffect, useRef } from 'react';
import axios from 'axios';
import { Clock, RefreshCw } from 'lucide-react';
import AlertsSection from './components/AlertsSection';
import SignalsTable from './components/SignalsTable';
import DateReplayBar from './components/DateReplayBar';
import MarketHealthMeter, { MarketHealth } from './components/MarketHealthMeter';
import SectorHealth from './components/SectorHealth';
import PortfolioTable from './components/PortfolioTable';
import TradeForm from './components/TradeForm';
import SystemInfoBox from './components/SystemInfoBox';
import PortfolioSummary from './components/PortfolioSummary';
import VolumeDetailModal from './components/VolumeDetailModal';
import PortfolioVolumeModal from './components/PortfolioVolumeModal';
import SignalDetailModal from './components/SignalDetailModal';
import BreakoutDetailModal from './components/BreakoutDetailModal';
import ReversalDetailModal from './components/ReversalDetailModal';
import OverheatedDetailModal from './components/OverheatedDetailModal';
import ReversalTracker from './components/ReversalTracker';
import QualityScreen from './components/QualityScreen';
import PortfolioDetailModal from './components/PortfolioDetailModal';
import SellDateModal from './components/SellDateModal';
import PurchaseHistoryModal from './components/PurchaseHistoryModal';
import RealizedPnl from './components/RealizedPnl';
import PriceHistoryModal from './components/PriceHistoryModal';
import { Signal, PortfolioItem, Alert, SystemStatus, PurchaseHistory, EntryGuidance } from './types';

// API Base URL
const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

export default function Dashboard() {
  // Data state
  const [signals, setSignals] = useState<Signal[]>([]);
  const [portfolio, setPortfolio] = useState<PortfolioItem[]>([]);
  const [alerts, setAlerts] = useState<Alert[]>([]);
  const [systemStatus, setSystemStatus] = useState<SystemStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [marketHealth, setMarketHealth] = useState<MarketHealth | null>(null);
  // ticker → Graham quality score (0–6); badges quality names in the Reversals list
  const [qualityMap, setQualityMap] = useState<Record<string, number>>({});

  // Historical replay ("time machine") state
  const [tradingDates, setTradingDates] = useState<string[]>([]);
  const [analyzedDates, setAnalyzedDates] = useState<string[]>([]); // already cached
  const [histDate, setHistDate] = useState<string | null>(null);   // null = live
  const [histLoading, setHistLoading] = useState(false);
  const [histError, setHistError] = useState<string | null>(null);
  const histDateRef = useRef<string | null>(null);
  useEffect(() => { histDateRef.current = histDate; }, [histDate]);

  // Trade Form State
  const [newTicker, setNewTicker] = useState('');
  const [newPrice, setNewPrice] = useState('');
  const [newQty, setNewQty] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [tickers, setTickers] = useState<string[]>([]);
  const [priceLoading, setPriceLoading] = useState(false);
  const [priceSource, setPriceSource] = useState<'auto' | 'manual' | null>(null);
  const [priceFetchError, setPriceFetchError] = useState<string | null>(null);
  const [entryGuidance, setEntryGuidance] = useState<EntryGuidance | null>(null);
  
  // Modal State
  const [activeModal, setActiveModal] = useState<number | null>(null);
  const [volumeModalSignal, setVolumeModalSignal] = useState<Signal | null>(null);
  const [breakoutModalSignal, setBreakoutModalSignal] = useState<Signal | null>(null);
  const [reversalModalSignal, setReversalModalSignal] = useState<Signal | null>(null);
  const [overheatedModalSignal, setOverheatedModalSignal] = useState<Signal | null>(null);
  const [portfolioVolumeModal, setPortfolioVolumeModal] = useState<{ ticker: string; volume: number } | null>(null);
  const [purchaseHistoryModal, setPurchaseHistoryModal] = useState<string | null>(null);
  const [purchaseHistory, setPurchaseHistory] = useState<PurchaseHistory[]>([]);

  const [priceHistoryModal, setPriceHistoryModal] = useState<{ ticker: string; currentPrice?: number } | null>(null);
  // Ticker whose "my sell date" picker is open
  const [sellDateFor, setSellDateFor] = useState<string | null>(null);

  // Keyboard shortcut handler
  useEffect(() => {
    const handleEscKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setActiveModal(null);
      }
    };
    document.addEventListener('keydown', handleEscKey);
    return () => document.removeEventListener('keydown', handleEscKey);
  }, []);

  // Fetch live data. When in replay mode, skip the live signals fetch so it
  // doesn't overwrite the historical signals being viewed.
  const fetchData = async (includeSignals = true) => {
    try {
      setLoading(true);
      // Independent calls: one slow or failing endpoint must not blank the
      // holdings table (Promise.all used to drop all three on any error).
      const [statusRes, portRes, alertRes] = await Promise.allSettled([
        axios.get(`${API_URL}/`, { timeout: 30000 }),
        axios.get(`${API_URL}/api/portfolio`, { timeout: 45000 }),
        axios.get(`${API_URL}/api/alerts`, { timeout: 30000 }),
      ]);
      if (statusRes.status === 'fulfilled') setSystemStatus(statusRes.value.data);
      if (portRes.status === 'fulfilled') setPortfolio(portRes.value.data);
      else console.error("Holdings failed to load", portRes.reason);
      if (alertRes.status === 'fulfilled') setAlerts(alertRes.value.data);
      if (includeSignals && histDateRef.current === null) {
        const sigRes = await axios.get(`${API_URL}/api/sniper-signals`);
        setSignals(sigRes.data);
        axios.get(`${API_URL}/api/market-health`).then((r) => setMarketHealth(r.data)).catch(() => {});
      }
    } catch (err) {
      console.error("API Error", err);
    } finally {
      setLoading(false);
    }
  };

  const refreshAnalyzedDates = () => {
    axios.get<string[]>(`${API_URL}/api/analyzed-dates`)
      .then((res) => setAnalyzedDates(res.data || []))
      .catch(() => { /* non-fatal */ });
  };

  // Load a past day's signals (lookahead-free; cached server-side).
  const loadHistorical = async (date: string) => {
    setHistDate(date);
    setHistError(null);
    setHistLoading(true);
    try {
      const res = await axios.get(`${API_URL}/api/sniper-signals/by-date`, {
        params: { date }, timeout: 180000,
      });
      setSignals(res.data);
      refreshAnalyzedDates(); // this date is now cached
      axios.get(`${API_URL}/api/market-health`, { params: { date } }).then((r) => setMarketHealth(r.data)).catch(() => {});
    } catch (err: unknown) {
      const e = err as { response?: { status?: number; data?: { detail?: string } } };
      setHistError(e.response?.status === 404
        ? `${date} wasn't a trading day — use Prev/Next.`
        : `Couldn't load ${date}. Try again.`);
    } finally {
      setHistLoading(false);
    }
  };

  const goLive = () => {
    setHistDate(null);
    setHistError(null);
    histDateRef.current = null;
    fetchData(true);
  };

  // Load the trading-date list + already-analyzed (cached) dates once.
  useEffect(() => {
    axios.get<string[]>(`${API_URL}/api/trading-dates`)
      .then((res) => setTradingDates(res.data || []))
      .catch(() => { /* non-fatal */ });
    refreshAnalyzedDates();
    // Fundamental quality scores (0–6) for the reversal-list quality badge.
    axios.get<{ stocks: Array<{ ticker: string; passed: number }> }>(`${API_URL}/api/quality-screen`)
      .then((res) => {
        const map: Record<string, number> = {};
        for (const s of res.data?.stocks || []) map[s.ticker] = s.passed;
        setQualityMap(map);
      })
      .catch(() => { /* non-fatal */ });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Auto-fetch and refresh. In replay mode, refresh only live portfolio/alerts.
  useEffect(() => {
    fetchData();
    const interval = setInterval(() => fetchData(histDateRef.current === null), 60000);
    return () => clearInterval(interval);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Trade form error message (inline, not alert)
  const [tradeError, setTradeError] = useState<string | null>(null);

  // Load the full ticker list once for autocomplete
  useEffect(() => {
    let cancelled = false;
    axios.get<string[]>(`${API_URL}/api/tickers`)
      .then((res) => { if (!cancelled) setTickers(res.data || []); })
      .catch(() => { /* non-fatal */ });
    return () => { cancelled = true; };
  }, []);

  // Auto-fetch last close when ticker is set to a valid symbol.
  // Debounced 250 ms so typing doesn't fire a request per keystroke.
  useEffect(() => {
    const ticker = newTicker.trim().toUpperCase();
    if (!ticker) { setPriceSource(null); setPriceFetchError(null); setEntryGuidance(null); return; }
    // Only auto-fetch if the symbol exists in the loaded list
    // (so typing partial chars doesn't fire requests).
    if (tickers.length > 0 && !tickers.includes(ticker)) return;
    // If user is in the middle of manually editing the price, don't overwrite
    if (priceSource === 'manual') return;

    let cancelled = false;
    const handle = setTimeout(() => {
      setPriceLoading(true);
      setPriceFetchError(null);
      axios.get<Array<{ close: number; date: string }>>(`${API_URL}/api/price-history/${ticker}`)
        .then((res) => {
          if (cancelled) return;
          // The endpoint returns oldest-first (last element = most recent close).
          const arr = res.data || [];
          const lastClose = arr.length > 0 ? arr[arr.length - 1].close : undefined;
          if (typeof lastClose === 'number' && lastClose > 0) {
            setNewPrice(String(lastClose));
            setPriceSource('auto');
          } else {
            setPriceFetchError('no recent close');
          }
        })
        .then(() =>
          axios.get<EntryGuidance>(`${API_URL}/api/entry-guidance/${ticker}`)
            .then((res) => { if (!cancelled) setEntryGuidance(res.data); })
            .catch(() => { if (!cancelled) setEntryGuidance(null); })
        )
        .catch(() => {
          if (!cancelled) setPriceFetchError('fetch failed');
        })
        .finally(() => { if (!cancelled) setPriceLoading(false); });
    }, 250);

    return () => { cancelled = true; clearTimeout(handle); };
    // priceSource intentionally excluded — we only re-fetch on ticker / list change
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [newTicker, tickers]);

  // Handle New Trade
  const handleAddTrade = async (e: React.FormEvent) => {
    e.preventDefault();
    setTradeError(null);

    const ticker = newTicker.trim().toUpperCase();
    const price = parseFloat(newPrice);
    const qty = parseInt(newQty, 10);

    if (!ticker) { setTradeError('Ticker is required.'); return; }
    if (Number.isNaN(price) || price <= 0) {
      setTradeError('Buy price must be a number greater than 0.'); return;
    }
    if (Number.isNaN(qty) || qty <= 0) {
      setTradeError('Quantity must be a positive whole number (not 0).'); return;
    }

    setSubmitting(true);
    try {
      await axios.post(`${API_URL}/api/trade`, {
        ticker, buy_price: price, quantity: qty,
      });
      setNewTicker(''); setNewPrice(''); setNewQty('');
      setPriceSource(null); setPriceFetchError(null);
      setTradeError(null);
      fetchData();
    } catch (err: unknown) {
      const e = err as {
        response?: { status?: number; data?: { detail?: unknown } };
        message?: string;
      };
      // FastAPI 422 returns detail as a list of validator errors — flatten cleanly
      let msg = '';
      const detail = e.response?.data?.detail;
      if (Array.isArray(detail)) {
        msg = detail.map((d: { msg?: string; loc?: unknown[] }) =>
          `${(d.loc || []).join('.')}: ${d.msg}`).join('; ');
      } else if (typeof detail === 'string') {
        msg = detail;
      } else {
        msg = e.message || 'Unknown error';
      }
      setTradeError(msg);
    } finally {
      setSubmitting(false);
    }
  };

  // Handle Sell / Remove Position — records the sale + realized P&L server-side
  const handleRemovePosition = async (ticker: string) => {
    const item = portfolio.find((p) => p.ticker === ticker);
    const suggested = item?.current_price ? String(item.current_price) : '';
    const input = prompt(
      `Sell ${ticker} — enter your actual sell price (tk).\n` +
      `The sale is journaled with realized P&L so your track record survives.`,
      suggested,
    );
    if (input === null) return; // cancelled
    const sellPrice = parseFloat(input);
    if (Number.isNaN(sellPrice) || sellPrice <= 0) {
      alert('❌ Sell price must be a number greater than 0.');
      return;
    }

    try {
      const res = await axios.delete(`${API_URL}/api/trade/${ticker}`, {
        params: { sell_price: sellPrice },
      });
      const sale = res.data?.sale;
      alert(sale
        ? `✅ Sold ${ticker} @ ${sale.sell_price} — realized ${sale.realized_pnl >= 0 ? '+' : ''}${sale.realized_pnl} tk (${sale.realized_pct >= 0 ? '+' : ''}${sale.realized_pct}%)`
        : `✅ ${ticker} removed from portfolio`);
      fetchData();
    } catch (err: unknown) {
      const maybeAxiosError = err as { response?: { data?: { detail?: string } }; message?: string };
      alert(`❌ Error: ${maybeAxiosError.response?.data?.detail || maybeAxiosError.message || 'Unknown error'}`);
    }
  };

  // Save (or clear, with null) the owner's own sell date for a holding.
  // Returns an error message for the picker to show, or null on success.
  const handleSaveSellDate = async (ticker: string, date: string | null): Promise<string | null> => {
    try {
      await axios.put(`${API_URL}/api/portfolio/${ticker}/sell-date`, { date });
      await fetchData(histDateRef.current === null);
      return null;
    } catch (err: unknown) {
      const e = err as { response?: { data?: { detail?: unknown } }; message?: string };
      const detail = e.response?.data?.detail;
      return typeof detail === 'string' ? detail : (e.message || 'Could not save the date.');
    }
  };

  // Handle Purchase History Click
  const handlePurchaseHistoryClick = async (ticker: string) => {
    try {
      const res = await axios.get(`${API_URL}/api/purchase-history/${ticker}`);
      setPurchaseHistory(res.data);
      setPurchaseHistoryModal(ticker);
    } catch (err) {
      console.error('Error fetching purchase history:', err);
    }
  };

  return (
    <div className="min-h-screen bg-gray-900 text-gray-100 p-4 md:p-8 font-mono">
      <div className="mb-6 flex items-center justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl md:text-3xl font-bold text-emerald-300">Signals Dashboard</h1>
          <p className="text-gray-500 text-sm">Real-time volume + reversal signals and your portfolio.</p>
        </div>
        <button
          onClick={() => fetchData()}
          disabled={loading}
          className="bg-blue-600 hover:bg-blue-700 disabled:bg-gray-600 px-3 py-1.5 rounded flex items-center gap-2 transition text-sm"
        >
          <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} /> Refresh
        </button>
      </div>

      {/* Last Update Info */}
      {systemStatus && (
        <div className="mb-6 bg-gray-800/50 border border-gray-700 rounded p-3 flex flex-wrap gap-4 text-sm">
          <div className="flex items-center gap-2">
            <Clock className="w-4 h-4 text-gray-400" />
            <span className="text-gray-400">Last Update:</span>
            <span className="text-gray-200">{systemStatus.last_update || 'N/A'}</span>
          </div>
          <div className="flex items-center gap-2">
            <Clock className="w-4 h-4 text-gray-400" />
            <span className="text-gray-400">Next Update:</span>
            <span className="text-blue-400">{systemStatus.next_update || '11 AM / 1 PM / 2:45 PM'}</span>
          </div>
        </div>
      )}

      <AlertsSection alerts={alerts} />

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-8">
        {/* MAIN CONTENT (LEFT - 2 COLS) */}
        <div className="lg:col-span-2 space-y-6">
          <DateReplayBar
            dates={tradingDates}
            analyzed={analyzedDates}
            viewing={histDate}
            loading={histLoading}
            error={histError}
            onAnalyze={loadHistorical}
            onLive={goLive}
          />
          <MarketHealthMeter data={marketHealth} asOf={histDate} />
          {histDate === null && <SectorHealth apiUrl={API_URL} />}
          <SignalsTable
            signals={signals}
            loading={loading || histLoading}
            marketHealthy={!!marketHealth?.healthy}
            marketBreadth={marketHealth?.breadth_pct ?? null}
            qualityMap={qualityMap}
            onVolumeClick={(signal) => setVolumeModalSignal(signal)}
            onInfoClick={(signal) => setActiveModal(signals.indexOf(signal))}
            onBreakoutInfoClick={(signal) => setBreakoutModalSignal(signal)}
            onReversalInfoClick={(signal) => setReversalModalSignal(signal)}
            onOverheatedInfoClick={(signal) => setOverheatedModalSignal(signal)}
            onPriceInfoClick={(signal) => setPriceHistoryModal({ ticker: signal.Ticker, currentPrice: signal.Price })}
            activeTicker={activeModal !== null && activeModal < signals.length ? signals[activeModal]?.Ticker ?? null : null}
          />

          <QualityScreen apiUrl={API_URL} />

          <ReversalTracker apiUrl={API_URL} />

          <PortfolioTable
            portfolio={portfolio}
            onVolumeClick={(ticker, volume) => setPortfolioVolumeModal({ ticker, volume })}
            onHistoryClick={handlePurchaseHistoryClick}
            onInfoClick={(index) => setActiveModal(signals.length + index)}
            onPriceInfoClick={(ticker, currentPrice) => setPriceHistoryModal({ ticker, currentPrice })}
            onSetDate={(ticker) => setSellDateFor(ticker)}
            onRemove={handleRemovePosition}
            activeModalIndex={activeModal !== null && activeModal >= signals.length ? activeModal - signals.length : null}
          />
        </div>

        {/* SIDEBAR (RIGHT - 1 COL) */}
        <div className="space-y-6">
          <TradeForm
            ticker={newTicker}
            price={newPrice}
            qty={newQty}
            submitting={submitting}
            error={tradeError}
            tickers={tickers}
            priceLoading={priceLoading}
            priceSource={priceSource}
            priceFetchError={priceFetchError}
            guidance={entryGuidance}
            onTickerChange={(v) => {
              setNewTicker(v);
              // Clear any pending error and reset the price source so a fresh
              // auto-fetch can run when the user picks a new symbol.
              setTradeError(null);
              setPriceSource(null);
              setNewPrice('');
              setEntryGuidance(null);
            }}
            onPriceChange={(v) => {
              setNewPrice(v);
              setTradeError(null);
              setPriceSource('manual'); // user is overriding; don't auto-overwrite
            }}
            onQtyChange={(v) => { setNewQty(v); setTradeError(null); }}
            onSubmit={handleAddTrade}
          />
          
          <SystemInfoBox />

          {portfolio.length > 0 && <PortfolioSummary portfolio={portfolio} />}

          <RealizedPnl apiUrl={API_URL} refreshKey={portfolio.length} />
        </div>
      </div>

      {/* MODALS */}
      {volumeModalSignal && (
        <VolumeDetailModal 
          signal={volumeModalSignal} 
          onClose={() => setVolumeModalSignal(null)} 
        />
      )}

      {portfolioVolumeModal && (
        <PortfolioVolumeModal 
          ticker={portfolioVolumeModal.ticker}
          currentVolume={portfolioVolumeModal.volume}
          onClose={() => setPortfolioVolumeModal(null)} 
        />
      )}

      {activeModal !== null && activeModal < signals.length && (
        <SignalDetailModal
          signal={signals[activeModal]}
          onClose={() => setActiveModal(null)}
        />
      )}

      {breakoutModalSignal && (
        <BreakoutDetailModal
          signal={breakoutModalSignal}
          breadth={marketHealth?.breadth_pct ?? null}
          onClose={() => setBreakoutModalSignal(null)}
        />
      )}

      {reversalModalSignal && (
        <ReversalDetailModal
          signal={reversalModalSignal}
          onClose={() => setReversalModalSignal(null)}
        />
      )}

      {overheatedModalSignal && (
        <OverheatedDetailModal
          signal={overheatedModalSignal}
          onClose={() => setOverheatedModalSignal(null)}
        />
      )}

      {activeModal !== null && activeModal >= signals.length && portfolio[activeModal - signals.length] && (
        <PortfolioDetailModal
          item={portfolio[activeModal - signals.length]}
          onSetDate={(ticker) => setSellDateFor(ticker)}
          onClose={() => setActiveModal(null)}
        />
      )}

      {sellDateFor && portfolio.find((p) => p.ticker === sellDateFor) && (
        <SellDateModal
          key={sellDateFor}
          item={portfolio.find((p) => p.ticker === sellDateFor)!}
          onSave={handleSaveSellDate}
          onClose={() => setSellDateFor(null)}
        />
      )}

      {purchaseHistoryModal && (
        <PurchaseHistoryModal 
          ticker={purchaseHistoryModal}
          history={purchaseHistory}
          onClose={() => setPurchaseHistoryModal(null)}
        />
      )}

      {priceHistoryModal && (
        <PriceHistoryModal
          ticker={priceHistoryModal.ticker}
          currentPrice={priceHistoryModal.currentPrice}
          onClose={() => setPriceHistoryModal(null)}
        />
      )}
    </div>
  );
}
