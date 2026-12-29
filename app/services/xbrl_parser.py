import math
from datetime import timedelta
import xml.etree.ElementTree as ET

from app.utils.logger import logger


# 1 crore = 10,000,000 units of the base currency.
# Monetary values in XBRL are reported in absolute currency units.
# For consistent analysis they are normalized to crores.
CRORE = 10_000_000


class XBRLParser:
    """
    Parse XBRL XML documents.

    Responsible only for reading XML and extracting normalized
    financial data. It does not download or store data.
    """

    def parse(self, xml_content: str):
        """
        Convert XML text into an ElementTree object.

        Parameters
        ----------
        xml_content : str
            Raw XML downloaded from NSE.

        Returns
        -------
        Element
            Root element of the XML tree.
        """

        return ET.fromstring(xml_content)

    def print_financial_tags(self, root):
        """
        Print financial tags that belong to the BSE/NSE taxonomy.
        """

        found = set()

        for element in root.iter():

            if "in-bse-fin" in element.tag:
                found.add(element.tag)

        for tag in sorted(found):
            print(tag)

    def export_tags(self, root, filename: str = "tags.txt"):
        """
        Export all unique XML tags to a text file.
        """

        tags = sorted({element.tag for element in root.iter()})

        with open(filename, "w") as file:
            for tag in tags:
                file.write(tag + "\n")

        print(f"Exported {len(tags)} tags.")

    def _to_number(self, value):
        """
        Convert XBRL value into float.

        Returns None if conversion fails.
        """

        if value is None:
            return None

        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _extract_units(self, root):
        """
        Build a map of XBRL unit ids to their measure text.
        """

        units = {}

        for element in root.iter():

            if element.tag.split("}")[-1] != "unit":
                continue

            unit_id = element.get("id")

            for child in element:

                if child.tag.split("}")[-1] != "measure":
                    continue

                units[unit_id] = (child.text or "").strip()
                break

        return units

    def _detect_currency(self, units):
        """
        Detect the reporting currency from the XBRL units.

        Returns
        -------
        str | None
            ISO currency code (e.g. "INR") or None.
        """

        for measure in units.values():

            if measure.startswith("iso4217:"):
                return measure.split(":")[1]

        return None

    def _normalize_monetary(self, value, measure):
        """
        Convert a monetary value into crores.

        Only iso4217 measures are monetary amounts and get scaled.
        Per-share values (e.g. EPS) and ratios are left unchanged.

        Returns None when the value cannot be converted.
        """

        if value is None:
            return None

        if measure and measure.startswith("iso4217:"):
            # Per-share values use the same currency prefix but must
            # never be scaled to crore.
            if "PerShare" in measure:
                return value
            return round(value / CRORE, 2)

        return value

    def _extract_contexts(self, root):
        """
        Build a map of context id -> (startDate, endDate) for period filtering.

        XBRL filings for Q4 audited results contain both quarterly (OneD,
        3 months) and annual (FourD, 12 months) contexts. We must pick
        the quarterly one for QoQ.
        """

        contexts = {}

        for element in root.iter():
            if element.tag.split("}")[-1] != "context":
                continue

            ctx_id = element.get("id")
            if not ctx_id:
                continue

            # Segment totals can share dates and tags with company totals.
            if any(node.tag.split("}")[-1] in {"explicitMember", "typedMember"}
                   for node in element.iter()):
                continue
            start = None
            end = None

            for child in element:
                if child.tag.split("}")[-1] == "period":
                    for sub in child:
                        tag = sub.tag.split("}")[-1]
                        if tag == "startDate":
                            start = (sub.text or "").strip()
                        elif tag == "endDate":
                            end = (sub.text or "").strip()
                        elif tag == "instant":
                            # Annual instant - not quarterly
                            end = (sub.text or "").strip()

            if start and end:
                contexts[ctx_id] = (start, end)
            elif end:
                # Instant context - treat as single day period
                contexts[ctx_id] = (end, end)

        return contexts

    def _is_quarterly_context(self, start, end):
        """Return True if the period duration looks like a quarter (~89-93 days)."""

        if not start or not end:
            return False

        try:
            from datetime import datetime

            s = datetime.strptime(start, "%Y-%m-%d")
            e = datetime.strptime(end, "%Y-%m-%d")
            delta = (e - s).days + 1  # inclusive
            return 85 <= delta <= 95
        except Exception:
            return False

    def _sanitize(self, data):
        """
        Remove non-finite values (NaN, Infinity) from the data.
        """

        for key, value in list(data.items()):

            if isinstance(value, float) and not math.isfinite(value):
                data[key] = None

        return data

    @staticmethod
    def _find_cumulative_context(contexts, expected_start, expected_end):
        """
        Find the shortest half-year context that ends at the target
        period end. Some Q2 filings only publish Apr-Sep cumulative
        figures, so the quarter must be derived by subtraction.
        """
        best = None
        best_days = None

        try:
            from datetime import datetime
        except Exception:
            return None

        for start, end in contexts.values():
            if not start or not end or end != expected_end:
                continue
            if start >= expected_start:
                continue

            try:
                days = (
                    datetime.strptime(end, "%Y-%m-%d")
                    - datetime.strptime(start, "%Y-%m-%d")
                ).days + 1
            except Exception:
                continue

            # Only a half-year cumulative period. A 12-month annual
            # period cannot be converted to one quarter safely.
            if not (100 < days <= 200):
                continue

            if best_days is None or days < best_days:
                best = (start, end)
                best_days = days

        return best

    def extract_with_comparatives(self, root, start, end):
        """Keep exact comparative columns under their source filing."""
        data = self.extract_financial_data(
            root, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"),
            allow_cumulative=True,
        )
        previous_end = start - timedelta(days=1)
        previous_start = previous_end.replace(month=previous_end.month - 2, day=1)
        periods = {
            "previous": (previous_start, previous_end),
            "yoy": (start.replace(year=start.year - 1), end.replace(year=end.year - 1)),
        }
        contexts = set(self._extract_contexts(root).values())
        data["comparatives"] = {}
        for key, (first, last) in periods.items():
            dates = (first.strftime("%Y-%m-%d"), last.strftime("%Y-%m-%d"))
            if dates not in contexts:
                continue
            column = self.extract_financial_data(root, *dates)
            if column.get("sales") is not None and column.get("net_profit") is not None:
                data["comparatives"][key] = column
        return data

    def extract_financial_data(
        self,
        root,
        expected_from=None,
        expected_to=None,
        allow_cumulative=False,
    ):
        """
        Extract and normalize important financial metrics from XBRL.

        Monetary values are normalized into crores. The original
        currency and unit information is preserved in the metadata
        keys. Missing tags are skipped safely.

        Returns
        -------
        dict
            Dictionary containing normalized values plus
            "currency" and "unit" metadata.
        """

        # Tags we care about.
        # Value = (metric, priority). The highest priority wins when
        # a filing contains several tags for the same metric.
        # This covers general companies, banks, NBFCs and insurers.
        tag_specs = {
            # Revenue / sales
            "RevenueFromOperations": ("sales", 100),
            "OperatingIncome": ("sales", 95),
            "GrossPremiumIncome": ("sales", 90),
            "Revenue": ("sales", 80),

            # Total income (used as sales fallback for banks)
            "Income": ("total_income", 100),
            "TotalIncome": ("total_income", 95),
            "InterestEarned": ("interest_earned", 100),

            "OtherIncome": ("other_income", 100),
            "Expenses": ("total_expenses", 100),
            "EmployeeBenefitExpense": ("employee_expense", 100),
            "FinanceCosts": ("finance_cost", 100),
            "DepreciationDepletionAndAmortisationExpense": ("depreciation", 100),

            # Profit before tax
            "ProfitBeforeTax": ("profit_before_tax", 100),
            "ProfitLossBeforeTax": ("profit_before_tax", 95),
            "ProfitLossFromOrdinaryActivitiesBeforeTax": ("profit_before_tax", 90),

            "TaxExpense": ("tax", 100),

            # Net profit (general, bank and insurance taxonomies)
            "ProfitLossForPeriod": ("net_profit", 100),
            "ProfitLossForThePeriod": ("net_profit", 100),
            "ProfitLossForPeriodFromContinuingOperations": ("net_profit", 95),
            "ProfitLossAfterTaxAndExtraordinaryItems": ("net_profit", 90),
            "ProfitLossAfterTax": ("net_profit", 85),
            "ProfitLossAfterTaxesMinorityInterestAndShareOfProfitLossOfAssociates": ("net_profit", 80),

            # Earnings per share
            "BasicEarningsLossPerShareFromContinuingOperations": ("basic_eps", 100),
            "BasicEarningsPerShareBeforeExtraordinaryItems": ("basic_eps", 95),
            "BasicEarningsPerShareAfterExtraordinaryItems": ("basic_eps", 90),
            "BasicEarningsLossPerShare": ("basic_eps", 85),
            "DilutedEarningsLossPerShareFromContinuingOperations": ("diluted_eps", 100),
            "DilutedEarningsPerShareBeforeExtraordinaryItems": ("diluted_eps", 95),
            "DilutedEarningsPerShareAfterExtraordinaryItems": ("diluted_eps", 90),
            "DilutedEarningsLossPerShare": ("diluted_eps", 85),

            # Bank operating profit
            "OperatingProfitBeforeProvisionAndContingencies": ("operating_profit", 100),
        }

        units = self._extract_units(root)

        currency = self._detect_currency(units)

        contexts = self._extract_contexts(root)

        # If expected period is known, we strictly match it.
        # Otherwise, we prefer quarterly contexts over annual.
        expected_start = None
        expected_end = None
        if expected_from and expected_to:
            try:
                from datetime import datetime
                # expected_from/to are like "01-Jan-2026" — convert to YYYY-MM-DD for comparison
                # Try to parse both formats
                for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
                    try:
                        expected_start = datetime.strptime(expected_from, fmt).strftime("%Y-%m-%d")
                        break
                    except Exception:
                        continue
                for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
                    try:
                        expected_end = datetime.strptime(expected_to, fmt).strftime("%Y-%m-%d")
                        break
                    except Exception:
                        continue
            except Exception:
                pass

        if (expected_from or expected_to) and not (expected_start and expected_end):
            raise ValueError("Both exact XBRL dates are required")

        def collect(start, end):
            """Extract metrics for one exact context period."""
            collected = {}
            best_rank = {}

            for element in root.iter():

                # Remove namespace
                tag = element.tag.split("}")[-1]

                spec = tag_specs.get(tag)

                if spec is None:
                    continue

                metric_key, tag_priority = spec

                # Context-based filtering
                ctx_id = element.get("contextRef")
                ctx_start, ctx_end = contexts.get(ctx_id, (None, None))

                if start and end:
                    # Exact period only when the target period is known.
                    if ctx_start != start or ctx_end != end:
                        continue
                    context_rank = 2

                elif ctx_start and ctx_end:
                    # Prefer a quarterly context over an annual context.
                    context_rank = (
                        2 if self._is_quarterly_context(ctx_start, ctx_end) else 0
                    )

                else:
                    context_rank = 1

                rank = (context_rank, tag_priority)

                if rank < best_rank.get(metric_key, (-1, -1)):
                    continue

                value = self._to_number(element.text)

                if value is None or not math.isfinite(value):
                    continue
                measure = units.get(element.get("unitRef"))
                if metric_key in {"basic_eps", "diluted_eps"}:
                    measure = None

                collected[metric_key] = self._normalize_monetary(value, measure)
                best_rank[metric_key] = rank

            # Resolve bank revenue before deciding whether to fall back to H1.
            if "sales" not in collected:
                if "total_income" in collected:
                    collected["sales"] = collected["total_income"]
                elif "interest_earned" in collected:
                    collected["sales"] = round(
                        collected["interest_earned"] + collected.get("other_income", 0), 2
                    )
            return collected

        data = collect(expected_start, expected_end)

        chosen_start = expected_start
        chosen_end = expected_end
        is_cumulative = False

        if allow_cumulative and expected_start and expected_end:
            if (
                data.get("sales") is None
                or data.get("net_profit") is None
            ):
                cumulative = self._find_cumulative_context(
                    contexts, expected_start, expected_end
                )

                if cumulative:
                    cum_start, cum_end = cumulative
                    cum_data = collect(cum_start, cum_end)

                    if (
                        cum_data.get("sales") is not None
                        and cum_data.get("net_profit") is not None
                    ):
                        data = cum_data
                        chosen_start = cum_start
                        chosen_end = cum_end
                        is_cumulative = True

        # ---------------------------------------------------------
        if data.get("sales") is not None:
            data["revenue"] = data["sales"]

        # ---------------------------------------------------------
        # Calculate derived financial metrics
        # ---------------------------------------------------------

        sales = data.get("sales")
        other_income = data.get("other_income", 0)
        finance_cost = data.get("finance_cost", 0)
        depreciation = data.get("depreciation", 0)
        profit_before_tax = data.get("profit_before_tax")
        net_profit = data.get("net_profit")

        # EBITDA
        # Formula:
        # EBITDA = Profit Before Tax + Finance Cost + Depreciation
        if (
            profit_before_tax is not None
            and finance_cost is not None
            and depreciation is not None
        ):
            data["ebitda"] = round(
                profit_before_tax
                + finance_cost
                + depreciation,
                2
            )

        # Operating Profit
        # Remove non-operating income. Keep a value that came
        # directly from the filing (for example a bank's operating
        # profit before provisions).
        if (
            data.get("operating_profit") is None
            and data.get("ebitda") is not None
            and other_income is not None
        ):
            data["operating_profit"] = round(
                data["ebitda"]
                - other_income,
                2
            )

        # Operating Profit Margin (OPM)
        if (
            sales
            and data.get("operating_profit") is not None
        ):
            data["opm"] = round(
                (
                    data["operating_profit"]
                    / sales
                ) * 100,
                2
            )

        # Net Profit Margin
        if (
            sales
            and net_profit is not None
        ):
            data["net_profit_margin"] = round(
                (
                    net_profit
                    / sales
                ) * 100,
                2
            )

        # ---------------------------------------------------------
        # Validation and metadata
        # ---------------------------------------------------------

        data = self._sanitize(data)

        for metric in ("sales", "net_profit"):

            if metric not in data:

                logger.warning(
                    "XBRL METRIC MISSING: %s",
                    metric
                )

        data["currency"] = currency or "INR"

        data["unit"] = "crore"

        data["conversion_factor"] = CRORE

        if chosen_start and chosen_end:
            data["period_from"] = chosen_start
            data["period_to"] = chosen_end

            try:
                from datetime import datetime

                data["period_days"] = (
                    datetime.strptime(chosen_end, "%Y-%m-%d")
                    - datetime.strptime(chosen_start, "%Y-%m-%d")
                ).days + 1
            except Exception:
                pass

        data["is_cumulative"] = is_cumulative

        return data