"""Read-only BSE corporate-action client used for OHLCV anomaly checks."""

from __future__ import annotations

import json
import re
import time
from datetime import date, datetime
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class BSECorporateActionError(RuntimeError):
    """Raised when BSE corporate-action data cannot be read or parsed."""


@dataclass(frozen=True)
class CorporateAction:
    scrip_code: str
    ex_date: str
    purpose: str
    price_factor: float


class BSECorporateActionsClient:
    """Fetch security-wise corporate actions from BSE's public read-only API."""

    BASE_URL = "https://api.bseindia.com/BseIndiaAPI/api/ScripWiseBindCompanybeta/w"

    def __init__(self, timeout: int = 30) -> None:
        self.timeout = timeout

    def _request(self, scrip_code: str, year: int) -> list[dict]:
        url = f"{self.BASE_URL}?{urlencode({'scripcode': scrip_code, 'year': year})}"
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "Referer": "https://www.bseindia.com/",
                "User-Agent": "Mozilla/5.0",
            },
            method="GET",
        )
        for attempt in range(3):
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, list):
                    raise BSECorporateActionError("BSE corporate-action response was not a list")
                return payload
            except HTTPError as exc:
                if exc.code not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise BSECorporateActionError(f"BSE corporate-action request failed ({exc.code})") from exc
                time.sleep(2**attempt)
            except (URLError, json.JSONDecodeError) as exc:
                if attempt == 2:
                    raise BSECorporateActionError(f"BSE corporate-action request failed: {exc}") from exc
                time.sleep(2**attempt)
        raise BSECorporateActionError("BSE corporate-action request failed")

    def get_adjustment_actions(
        self, scrip_code: str, start_date: str, end_date: str
    ) -> list[CorporateAction]:
        start = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
        actions: list[CorporateAction] = []
        for year in range(start.year, end.year + 1):
            for row in self._request(str(scrip_code).strip(), year):
                purpose = str(row.get("Purpose", "")).strip()
                ex_date = self._parse_bse_date(
                    row.get("ExDate")
                    or row.get("exdate")
                    or row.get("Ex_date")
                    or row.get("ex_date")
                )
                factor = self._parse_price_factor(purpose)
                if ex_date is None or factor is None or not (start <= ex_date <= end):
                    continue
                actions.append(
                    CorporateAction(
                        scrip_code=str(scrip_code).strip(),
                        ex_date=ex_date.isoformat(),
                        purpose=purpose,
                        price_factor=factor,
                    )
                )
        return sorted(set(actions), key=lambda action: (action.ex_date, action.purpose))

    @staticmethod
    def _parse_bse_date(value: object) -> date | None:
        text = str(value or "").strip()
        for fmt in ("%Y%m%d", "%d %b %Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
        return None

    @staticmethod
    def _parse_price_factor(purpose: str) -> float | None:
        normalized = purpose.casefold()
        if not any(word in normalized for word in ("split", "sub division", "sub-division", "bonus")):
            return None

        face_value = re.search(
            r"from\s+rs\.?\s*(\d+(?:\.\d+)?)\s*/?\s*-?\s*to\s+rs\.?\s*(\d+(?:\.\d+)?)",
            normalized,
        )
        if face_value:
            old_value = float(face_value.group(1))
            new_value = float(face_value.group(2))
            if old_value > 0 and new_value > 0:
                return old_value / new_value

        bonus = re.search(r"bonus\s+issue\s+(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)", normalized)
        if bonus:
            new_shares = float(bonus.group(1))
            existing_shares = float(bonus.group(2))
            if existing_shares > 0:
                return (existing_shares + new_shares) / existing_shares
        return None
