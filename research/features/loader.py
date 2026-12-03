"""Parquet loader + 1-minute panel builder.

Читает trades_*/book_*/ctx_*/bbo_*.parquet, dedup трейды по tid, строит
один DataFrame на символ с 1-минутными строками. Каждая строка —
агрегаты за минуту + последний snapshot book/ctx/bbo.

Schema output panel[symbol]:
    ts (minute boundary, unix seconds)
    n_trades, volume, buy_vol, sell_vol, cvd_delta
    open, high, low, close, vwap
    mid, spread_bps, best_bid_sz, best_ask_sz
    bid_vol_5, ask_vol_5, bid_vol_20, ask_vol_20, imb_5, imb_20
    l1_bid_px, l1_bid_sz, l1_ask_px, l1_ask_sz          (from bbo)
    mark_px, oracle_px, funding, open_interest, premium (from ctx)
"""
from __future__ import annotations

import glob
import os
from pathlib import Path

import pandas as pd


def _load_concat(pattern: str) -> pd.DataFrame:
    files = sorted(glob.glob(pattern))
    if not files:
        return pd.DataFrame()
    parts = []
    for f in files:
        try:
            parts.append(pd.read_parquet(f))
        except Exception:
            continue  # corrupt part (e.g. mid-write)
    if not parts:
        return pd.DataFrame()
    return pd.concat(parts, ignore_index=True)


def load_trades(root: str, symbol: str) -> pd.DataFrame:
    df = _load_concat(f"{root}/trades_{symbol}_*.parquet")
    if df.empty:
        return df
    # A3-style dedup
    if "tid" in df.columns:
        df = df.drop_duplicates(subset=["tid"], keep="first")
    df = df.sort_values("ts").reset_index(drop=True)
    return df


def load_book(root: str, symbol: str) -> pd.DataFrame:
    df = _load_concat(f"{root}/book_{symbol}_*.parquet")
    if df.empty:
        return df
    return df.sort_values("ts").drop_duplicates(subset=["ts"], keep="last").reset_index(drop=True)


def load_ctx(root: str, symbol: str) -> pd.DataFrame:
    df = _load_concat(f"{root}/ctx_{symbol}_*.parquet")
    if df.empty:
        return df
    return df.sort_values("ts").reset_index(drop=True)


def load_bbo(root: str, symbol: str) -> pd.DataFrame:
    df = _load_concat(f"{root}/bbo_{symbol}_*.parquet")
    if df.empty:
        return df
    return df.sort_values("ts").drop_duplicates(subset=["ts"], keep="last").reset_index(drop=True)


def build_panel_for_symbol(root: str, symbol: str) -> pd.DataFrame:
    trades = load_trades(root, symbol)
    book   = load_book(root, symbol)
    ctx    = load_ctx(root, symbol)
    bbo    = load_bbo(root, symbol)
    if trades.empty or book.empty:
        return pd.DataFrame()

    # Minute bucket
    trades["minute"] = (trades["ts"].astype("int64") // 60) * 60

    agg_trades = trades.groupby("minute").agg(
        n_trades=("ts", "count"),
        volume=("size", "sum"),
        open=("price", "first"),
        high=("price", "max"),
        low=("price", "min"),
        close=("price", "last"),
    )
    buy_vol  = trades[trades["side"] == "buy"].groupby("minute")["size"].sum()
    sell_vol = trades[trades["side"] == "sell"].groupby("minute")["size"].sum()
    agg_trades["buy_vol"]  = buy_vol.reindex(agg_trades.index, fill_value=0.0)
    agg_trades["sell_vol"] = sell_vol.reindex(agg_trades.index, fill_value=0.0)
    agg_trades["cvd_delta"] = agg_trades["buy_vol"] - agg_trades["sell_vol"]
    # VWAP
    notional_sum = (trades["price"] * trades["size"]).groupby(trades["minute"]).sum()
    agg_trades["vwap"] = notional_sum / agg_trades["volume"]

    # Для book / ctx / bbo — last snapshot внутри минуты
    def _last_in_minute(df: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
        if df.empty: return pd.DataFrame(columns=cols)
        d = df.copy()
        d["minute"] = (d["ts"].astype("int64") // 60) * 60
        return d.groupby("minute")[cols].last()

    book_cols = ["mid", "spread_bps", "best_bid_size", "best_ask_size",
                 "bid_vol_5", "ask_vol_5", "bid_vol_20", "ask_vol_20",
                 "imb_5", "imb_20"]
    book_cols_present = [c for c in book_cols if c in book.columns]
    book_agg = _last_in_minute(book, book_cols_present)

    ctx_cols = ["mark_px", "oracle_px", "funding", "open_interest", "premium"]
    ctx_cols_present = [c for c in ctx_cols if c in ctx.columns]
    ctx_agg = _last_in_minute(ctx, ctx_cols_present)

    bbo_cols = ["bid_px", "bid_sz", "ask_px", "ask_sz"]
    bbo_cols_present = [c for c in bbo_cols if c in bbo.columns]
    bbo_agg = _last_in_minute(bbo, bbo_cols_present)
    if not bbo_agg.empty:
        bbo_agg = bbo_agg.rename(columns={
            "bid_px": "l1_bid_px", "bid_sz": "l1_bid_sz",
            "ask_px": "l1_ask_px", "ask_sz": "l1_ask_sz",
        })

    # Полный minute range — заполним forward-fill
    all_min = agg_trades.index.union(book_agg.index)
    if not all_min.empty:
        full = pd.RangeIndex(all_min.min(), all_min.max() + 1, 60)
        panel = pd.DataFrame(index=full)
        panel = panel.join(agg_trades, how="left").fillna(0)   # нет трейдов за минуту → 0
        panel = panel.join(book_agg, how="left").ffill()
        if not ctx_agg.empty:
            panel = panel.join(ctx_agg, how="left").ffill()
        if not bbo_agg.empty:
            panel = panel.join(bbo_agg, how="left").ffill()
        panel = panel.reset_index().rename(columns={"index": "ts"})
        panel["symbol"] = symbol
        return panel
    return pd.DataFrame()


def load_panel(root: str, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """Главная entry-point функция. Возвращает {symbol: panel_df}."""
    root = str(Path(root).resolve())
    out = {}
    for sym in symbols:
        p = build_panel_for_symbol(root, sym)
        if not p.empty:
            out[sym] = p
    return out
