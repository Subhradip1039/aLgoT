"""Small read-only client for INDmoney/INDstocks market-data APIs."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from io import StringIO
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd


class IndmoneyAPIError(RuntimeError):
    """Raised when an INDmoney API request cannot be completed."""


class INDmoneyClient:
    """Read-only client for INDmoney instrument and historical-data endpoints."""

    BASE_URL = "https://api.indstocks.com"
    TOKEN_ENV_VAR = "INDSTOCKS_TOKEN"
    MAX_HISTORICAL_CODES = 5
    MAX_QUOTE_CODES = 10
    DAILY_WINDOW_DAYS = 360

    def __init__(self, token: str | None = None, timeout: int = 30) -> None:
        self.token = (token or os.getenv(self.TOKEN_ENV_VAR, "")).strip()
        if not self.token:
            raise IndmoneyAPIError(
                f"Missing {self.TOKEN_ENV_VAR}. Set the INDmoney access token "
                "in the environment before running the pipeline."
            )
        self.timeout = timeout

    def _request(self, path: str, params: dict[str, Any]) -> str:
        url = f"{self.BASE_URL}{path}?{urlencode(params)}"
        request = Request(
            url,
            headers={"Authorization": self.token, "Accept": "application/json,text/csv"},
            method="GET",
        )
        for attempt in range(3):
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    return response.read().decode("utf-8")
            except HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                retryable = exc.code == 429 or exc.code >= 500
                if not retryable or attempt == 2:
                    raise IndmoneyAPIError(
                        f"INDmoney request failed ({exc.code}) for {path}: {body}"
                    ) from exc
                time.sleep(2**attempt)
            except URLError as exc:
                if attempt == 2:
                    raise IndmoneyAPIError(f"INDmoney connection failed: {exc.reason}") from exc
                time.sleep(2**attempt)
        raise IndmoneyAPIError(f"INDmoney request failed for {path}")

    def get_equity_instruments(self) -> pd.DataFrame:
        csv_text = self._request("/market/instruments", {"source": "equity"})
        return pd.read_csv(StringIO(csv_text), dtype=str).fillna("")

    def get_index_instruments(self) -> pd.DataFrame:
        csv_text = self._request("/market/instruments", {"source": "index"})
        return pd.read_csv(StringIO(csv_text), dtype=str).fillna("")

    def resolve_index_code(self, index_name: str = "NIFTY 50") -> str:
        instruments = self.get_index_instruments()
        if instruments.shape[1] < 3:
            raise IndmoneyAPIError("INDmoney index instrument file has an unexpected shape")
        name_column = instruments.columns[1]
        id_column = instruments.columns[2]
        matches = instruments[
            instruments[name_column].str.strip().str.casefold() == index_name.casefold()
        ]
        if matches.empty:
            raise IndmoneyAPIError(f"Index {index_name!r} was not found in INDmoney instruments")
        return f"NIDX_{matches.iloc[0][id_column].strip()}"

    def validate_bse_codes(self, codes: list[str]) -> None:
        instruments = self.get_equity_instruments()
        required = {"EXCH", "SECURITY_ID"}
        if not required.issubset(instruments.columns):
            raise IndmoneyAPIError("INDmoney equity instrument file lacks EXCH/SECURITY_ID columns")
        known = set(
            instruments.loc[
                instruments["EXCH"].str.upper().eq("BSE"), "SECURITY_ID"
            ].str.strip()
        )
        missing = [code for code in codes if str(code).strip() not in known]
        if missing:
            raise IndmoneyAPIError(
                "These BSE codes were not found in INDmoney's equity instrument master: "
                + ", ".join(missing)
            )

    def get_market_caps(self, scrip_codes: list[str]) -> dict[str, float]:
        """Return available market caps from INDmoney full quotes."""
        market_caps: dict[str, float] = {}
        for start in range(0, len(scrip_codes), self.MAX_QUOTE_CODES):
            batch = scrip_codes[start:start + self.MAX_QUOTE_CODES]
            if not batch:
                continue
            payload = json.loads(
                self._request("/market/quotes/full", {"scrip-codes": ",".join(batch)})
            )
            for code, quote in payload.get("data", {}).items():
                value = quote.get("market_cap")
                if value in (None, ""):
                    continue
                try:
                    market_caps[code] = float(str(value).replace(",", ""))
                except (TypeError, ValueError):
                    continue
            if start + self.MAX_QUOTE_CODES < len(scrip_codes):
                time.sleep(0.25)
        return market_caps

    def get_historical_candles(
        self, scrip_codes: list[str], start: datetime, end: datetime
    ) -> dict[str, list[dict[str, Any]]]:
        if not scrip_codes:
            return {}
        if len(scrip_codes) > self.MAX_HISTORICAL_CODES:
            raise ValueError("INDmoney allows at most five scrip codes per historical request")
        if start >= end:
            raise ValueError("Historical-data start must be before end")
        payload = self._request(
            "/market/historical/1day",
            {
                "scrip-codes": ",".join(scrip_codes),
                "start_time": int(start.timestamp() * 1000),
                "end_time": int(end.timestamp() * 1000),
            },
        )
        response = json.loads(payload)
        if response.get("success") is not True:
            raise IndmoneyAPIError(f"INDmoney historical-data response was unsuccessful: {response}")
        result: dict[str, list[dict[str, Any]]] = {}
        for code in scrip_codes:
            candles = response.get("data", {}).get(code, {}).get("candles")
            result[code] = candles or []
        return result

    def fetch_daily_history(
        self,
        scrip_codes: list[str],
        minimum_rows: int = 400,
        end: datetime | None = None,
    ) -> dict[str, pd.DataFrame]:
        if len(scrip_codes) > self.MAX_HISTORICAL_CODES:
            raise ValueError("Batch scrip_codes into groups of five or fewer")
        end = end or datetime.now().astimezone()
        current_end = end
        collected: dict[str, list[dict[str, Any]]] = {code: [] for code in scrip_codes}
        for _ in range(4):
            start = current_end - timedelta(days=self.DAILY_WINDOW_DAYS)
            window = self.get_historical_candles(scrip_codes, start, current_end)
            for code, candles in window.items():
                collected[code].extend(candles)
            if all(len(candles) >= minimum_rows for candles in collected.values()):
                break
            current_end = start - timedelta(seconds=1)

        output: dict[str, pd.DataFrame] = {}
        for code, candles in collected.items():
            if not candles:
                output[code] = pd.DataFrame()
                continue
            frame = pd.DataFrame(candles).rename(
                columns={"o": "Open", "h": "High", "l": "Low", "c": "Close", "v": "Volume"}
            )
            frame["date"] = (
                pd.to_datetime(frame["ts"], unit="s", utc=True)
                .dt.tz_convert("Asia/Kolkata")
                .dt.strftime("%Y-%m-%d")
            )
            frame = frame[["date", "Open", "High", "Low", "Close", "Volume"]]
            for column in ["Open", "High", "Low", "Close", "Volume"]:
                frame[column] = pd.to_numeric(frame[column], errors="coerce")
            frame = frame.dropna().drop_duplicates(subset=["date"]).sort_values("date")
            frame["Volume"] = frame["Volume"].astype(int)
            output[code] = frame.set_index("date")
        return output
