from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.sql import func

from backend.database import Base


class DeliveryDocumentation(Base):
    """
    ORM model matching the columns queried by backend/routes/delivery_documentations.py.
    Note: Live Aiven MySQL schema constraints (indexes/FKs) must still be verified on staging.
    """

    __tablename__ = "delivery_documentations"

    documentation_id = Column(Integer, primary_key=True, index=True)
    request_id = Column(Integer, ForeignKey("assistance_requests.request_id"), nullable=False, index=True)
    staff_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    remarks = Column(Text, nullable=False)
    file_path = Column(Text, nullable=False)
    status = Column(String(50), nullable=False, default="pending_review")
    submitted_at = Column(DateTime, server_default=func.now())
    reviewed_at = Column(DateTime, nullable=True)
    reviewed_by = Column(Integer, ForeignKey("users.user_id"), nullable=True)
