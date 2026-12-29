from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.company import Company


class CompanyRepository:
    """
    Handles all database operations related to companies.
    """

    def __init__(self, db: Session):
        self.db = db

    def get_by_symbol(self, symbol: str):
        """
        Return a company using its unique NSE symbol.
        """
        return (
            self.db.query(Company)
            .filter(Company.symbol == symbol)
            .first()
        )

    def exists(self, symbol: str) -> bool:
        """
        Check whether a company already exists.
        """
        return self.get_by_symbol(symbol) is not None

    def upsert(self, company_data: dict, *, active_symbols=None):
        """
        Insert a new company or update an existing one.

        Match the current symbol or an unambiguous NSE symbol change.
        Do not merge two existing companies or rename a live symbol.

        Returns
        -------
        (Company, str)
            The company record and its state:
            "created", "updated", or "unchanged".
        """

        symbol = company_data.get("symbol")

        existing = self.get_by_symbol(symbol)
        isin = (company_data.get("isin") or "").strip().upper() or None
        owner = None
        if isin and (not existing or existing.isin != isin):
            owner = self.db.query(Company).filter(Company.isin == isin).first()
        changed = False
        if owner is not None and owner != existing:
            if existing or active_symbols is None or owner.symbol in active_symbols:
                return owner, "conflict"
            existing = owner
            existing.symbol = symbol
            changed = True

        if existing is None:

            company = Company(
                symbol=symbol,
                company_name=company_data.get("company_name"),
                sector=company_data.get("sector"),
                industry=company_data.get("industry"),
                isin=isin,
                listing_status=company_data.get("listing_status", True)
            )

            self.db.add(company)

            try:
                self.db.commit()
            except IntegrityError:
                # A concurrent insert won the race for this symbol.
                # Return the already-stored record instead of crashing.
                self.db.rollback()

                existing = self.get_by_symbol(symbol)

                if existing is not None:
                    return existing, "unchanged"

                raise

            self.db.refresh(company)

            return company, "created"

        if (
            company_data.get("company_name")
            and existing.company_name != company_data["company_name"]
        ):
            existing.company_name = company_data["company_name"]
            changed = True

        if isin and existing.isin != isin:
            existing.isin = isin
            changed = True

        listing_status = company_data.get("listing_status")

        if (
            listing_status is not None
            and existing.listing_status != listing_status
        ):
            existing.listing_status = listing_status
            changed = True

        if changed:
            try:
                self.db.commit()
            except IntegrityError:
                self.db.rollback()
                raise
            self.db.refresh(existing)
            return existing, "updated"

        return existing, "unchanged"