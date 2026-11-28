"""Versioned, source-reviewed NEPSE security lifecycle overrides.

The upstream OHLCV catalogue is useful for price history, but its listed
field is not a reliable live trading-status feed. These overrides keep known
delistings, suspensions and acquisitions out of the tradable scan universe
without deleting their historical prices or signal records.
"""

from __future__ import annotations

from datetime import date
from typing import Any

LIFECYCLE_REVIEWED_ON = "2026-11-28"

SYMBOL_LIFECYCLE_OVERRIDES: dict[str, dict[str, Any]] = {
    "CFL": {
        "listing_status": "listed",
        "trading_status": "suspended",
        "is_tradable": False,
        "liquidity_flag": "not_applicable",
        "status_reason": "Crystal Finance is still shown as a listed ordinary share but its NEPSE trading status is suspended. Exclude it from new trade analysis until an exchange resumption notice is confirmed.",
        "successor_symbol": None,
        "verified_on": LIFECYCLE_REVIEWED_ON,
        "sources": [
            {
                "label": "NEPSE Portfolio Tracker — CFL trading status",
                "url": "https://nepseportfoliotracker.app/script/cfl-crystal-finance-ltd",
            },
            {
                "label": "Nepal Stock Today — historical NEPSE transaction-suspension list",
                "url": "https://nepalstocktoday.com/classification-of-listed-conpanies/",
            },
        ],
    },
    "CMB": {
        "listing_status": "listed",
        "trading_status": "suspended",
        "is_tradable": False,
        "liquidity_flag": "not_applicable",
        "status_reason": "Capital Merchant Banking & Finance remains a listed ordinary share but its NEPSE trading status is suspended. Exclude it from new trade analysis until an exchange resumption notice is confirmed.",
        "successor_symbol": None,
        "verified_on": LIFECYCLE_REVIEWED_ON,
        "sources": [
            {
                "label": "NEPSE Portfolio Tracker — CMB trading status",
                "url": "https://nepseportfoliotracker.app/script/cmb-capital-merchant-bank-finance-co-ltd",
            },
            {
                "label": "Nepal Stock Today — historical NEPSE transaction-suspension list",
                "url": "https://nepalstocktoday.com/classification-of-listed-conpanies/",
            },
        ],
    },
    "KRBL": {
        "listing_status": "listed",
        "trading_status": "suspended",
        "is_tradable": False,
        "liquidity_flag": "not_applicable",
        "status_reason": "Current development-bank registry lists Karnali Development Bank as suspended; trading must not be inferred from the upstream catalogue's generic listed flag.",
        "successor_symbol": None,
        "verified_on": LIFECYCLE_REVIEWED_ON,
        "sources": [
            {
                "label": "NEPSE Portfolio Tracker — KRBL trading status",
                "url": "https://nepseportfoliotracker.app/script/krbl-karnali-development-bank-limited",
            },
            {
                "label": "Merolagani — NRB-appointed management notice for KRBL",
                "url": "https://cdn.merolagani.com/AnnouncementDetail.aspx?id=68013&ntf=true",
            },
        ],
    },
    "WNLB": {
        "listing_status": "acquired",
        "trading_status": "ceased_as_separate_security",
        "is_tradable": False,
        "liquidity_flag": "not_applicable",
        "status_reason": "Wean Nepal Laghubitta was acquired by Swarojgar Laghubitta (SLBBL) in September 2026 and is no longer traded as a separate security.",
        "successor_symbol": "SLBBL",
        "verified_on": LIFECYCLE_REVIEWED_ON,
        "sources": [
            {
                "label": "Merolagani — SLBBL acquisition and joint-transactions notice",
                "url": "https://aichart.merolagani.com/AnnouncementDetail.aspx?id=67095",
            },
            {
                "label": "Merolagani — acquisition notice republished 1 Oct 2026",
                "url": "https://cdn.merolagani.com/AnnouncementDetail.aspx?id=67713&ntf=true",
            },
        ],
    },
    "NLO": {
        "listing_status": "listed",
        "trading_status": "low_liquidity",
        "is_tradable": True,
        "liquidity_flag": "very_low",
        "status_reason": "Nepal Lube Oil remains listed, including a bonus-share listing notice in November 2026, but the available price sources show very sparse trading. Keep it in the universe and suppress signals when the saved price history exceeds the normal freshness window.",
        "successor_symbol": None,
        "verified_on": LIFECYCLE_REVIEWED_ON,
        "sources": [
            {
                "label": "ShareSansar — NLO bonus shares listed on NEPSE, 25 Nov 2026",
                "url": "https://www.sharesansar.com/index.php/newsdetail/bonus-shares-of-nepal-lube-oil-limited-listed-on-nepse-2026-11-25",
            },
            {
                "label": "Merolagani — NLO bonus share listing notice, 25 Nov 2026",
                "url": "https://eng.merolagani.com/AnnouncementDetail.aspx?id=68565&ntf=true",
            },
        ],
    },
    "BNL": {
        "listing_status": "listed",
        "trading_status": "thinly_traded",
        "is_tradable": True,
        "liquidity_flag": "low",
        "last_verified_trade_date": "2026-11-23",
        "status_reason": "Bottlers Nepal (Balaju) remains listed. The latest market-data record shows only a small number of shares traded; a missing 27 November bar is not evidence of delisting.",
        "successor_symbol": None,
        "verified_on": LIFECYCLE_REVIEWED_ON,
        "sources": [
            {
                "label": "Merolagani — NEPSE listed-company registry data for BNL",
                "url": "https://www.merolagani.com/CompanyList.aspx",
            },
            {
                "label": "QuantNepal — BNL recent trading sessions and volumes",
                "url": "https://www.quantnepal.com/nepse/BNL",
            },
        ],
    },
}


def get_symbol_lifecycle(
    symbol: str,
    last_price_date: date | str | None = None,
) -> dict[str, Any]:
    """Return current listing/trading status and provenance for one symbol."""
    normalized = str(symbol or "").strip().upper()
    override = SYMBOL_LIFECYCLE_OVERRIDES.get(normalized, {})
    if isinstance(last_price_date, date):
        observed_date = last_price_date.isoformat()
    elif last_price_date:
        observed_date = str(last_price_date)[:10]
    else:
        observed_date = None

    return {
        "symbol": normalized,
        "listing_status": override.get("listing_status", "listed"),
        "trading_status": override.get("trading_status", "normal"),
        "is_tradable": bool(override.get("is_tradable", True)),
        "liquidity_flag": override.get("liquidity_flag", "normal"),
        "status_reason": override.get("status_reason", ""),
        "successor_symbol": override.get("successor_symbol"),
        "last_verified_trade_date": override.get("last_verified_trade_date"),
        "last_price_date": observed_date,
        "verified_on": override.get("verified_on"),
        "sources": [dict(source) for source in override.get("sources", [])],
    }


def is_symbol_tradable(symbol: str) -> bool:
    """Whether a symbol is currently eligible for new buy/sell analysis."""
    return bool(get_symbol_lifecycle(symbol)["is_tradable"])


def non_tradable_lifecycle_overrides() -> list[dict[str, Any]]:
    """Return reviewed exclusions to apply to existing stock rows."""
    return [
        get_symbol_lifecycle(symbol)
        for symbol, override in sorted(SYMBOL_LIFECYCLE_OVERRIDES.items())
        if not override.get("is_tradable", True)
    ]


def listed_liquidity_watchlist() -> list[dict[str, Any]]:
    """Return listed symbols retained in the universe but flagged for liquidity."""
    return [
        get_symbol_lifecycle(symbol)
        for symbol, override in sorted(SYMBOL_LIFECYCLE_OVERRIDES.items())
        if override.get("is_tradable", True)
        and override.get("liquidity_flag", "normal") != "normal"
    ]
