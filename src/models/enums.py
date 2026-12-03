from enum import Enum


class UserRole(str, Enum):
    OWNER = "owner"
    PM = "pm"
    SALES = "sales"
    DISABLED = "disabled"


class Direction(str, Enum):
    CHILLY_PEPPER = "Chilly Pepper"
    TRAFFIC_JET = "Traffic Jet"
    RESTO_COMMUNICATION = "Resto Communication"


class WorkStatus(str, Enum):
    ACTIVE = "в работе"
    COMPLETED = "завершен"
    PAUSED = "на паузе"


class PaymentStatus(str, Enum):
    OK = "ок"
    WAITING = "ожидает"
    DEBT = "задолженность"


class DocType(str, Enum):
    CONTRACT = "contract"
    ADDENDUM = "addendum"


class ContractStatus(str, Enum):
    DRAFT = "draft"
    SIGNED = "signed"
    SUPERSEDED = "superseded"


class ObligationStatus(str, Enum):
    PENDING = "pending"
    PARTIAL = "partial"
    PAID = "paid"
    OVERDUE = "overdue"


class PaymentRecordStatus(str, Enum):
    CONFIRMED = "confirmed"
    MANUAL_REVIEW = "manual_review"
    REFUNDED = "refunded"


class BillingType(str, Enum):
    MONTHLY = "monthly"
    ONE_TIME = "one_time"


class RegistryContractStatus(str, Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    ARCHIVED = "archived"


class AccountingDocumentType(str, Enum):
    INVOICE = "invoice"
    ACT = "act"
    UPD = "upd"


class AccountingDocumentStatus(str, Enum):
    PLANNED = "planned"
    PREPARED = "prepared"
    ISSUED = "issued"
    SIGNED = "signed"
    CANCELLED = "cancelled"
