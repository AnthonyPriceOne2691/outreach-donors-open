"""Модели. Импортируются здесь все — иначе Alembic не увидит часть таблиц."""

from backend.features.core.models.access import AuditLogModel, RecoveryCodeModel, UserModel
from backend.features.core.models.advertiser import (
    AdvertiserJudgementModel,
    AutoRoundModel,
    AutoRoundSwitchModel,
    CandidateMemoryModel,
    CandidateModel,
    JudgeBandModel,
    JudgeNightModel,
)
from backend.features.core.models.advertisers import AdvertiserModel, SupplierDonorModel
from backend.features.core.models.agent import AgentDraftModel, AgentSettingsModel
from backend.features.core.models.attachment import ReplyAttachmentModel
from backend.features.core.models.crawl import (
    CrawlAlwaysSignalModel,
    CrawlAlwaysSwitchModel,
    CrawlBacklogModel,
    CrawlDepthModel,
    CrawlNightModel,
    CrawlRunModel,
    DonorLoadHostModel,
    DonorLoadModel,
    OutLinkModel,
)
from backend.features.core.models.domain import DomainModel
from backend.features.core.models.donor import ContactModel, DonorModel
from backend.features.core.models.form_letter import FormLetterModel
from backend.features.core.models.lead_kommo import LeadKommoModel
from backend.features.core.models.lead_letter import LeadLetterModel
from backend.features.core.models.ops import (
    AhrefsCapModel,
    AhrefsKeySnapshotModel,
    HunterAccountSnapshotModel,
    HunterCapModel,
    LlmCapModel,
    SuppressionModel,
    UsageRecordModel,
)
from backend.features.core.models.outgoing_attachment import OutgoingAttachmentModel
from backend.features.core.models.outreach import (
    CampaignModel,
    MessageModel,
    QueueAutosendModel,
    ReplyModel,
    SenderHealthModel,
    SenderModel,
    SendingDomainModel,
    ThreadModel,
)
from backend.features.core.models.redirect import LeadRedirectModel
from backend.features.core.models.run import (
    RunCandidateModel,
    RunModel,
    RunSettingsModel,
    RunVerdictModel,
)
from backend.features.sales.models import (
    SalesChainTemplateModel,
    SalesDraftNoticeModel,
    SalesHandoffModel,
    SalesHypothesisModel,
    SalesKbEntryModel,
    SalesLeadModel,
    SalesSettingsModel,
    SalesStoplistModel,
    SalesThreadModel,
)
from backend.features.sales.plan_models import (
    SalesPlanHypothesisModel,
    SalesPlanKeywordModel,
    SalesPlanModel,
)
from backend.features.sales.segment_models import (
    SalesSegmentCandidateModel,
    SalesSegmentHelpModel,
    SalesSegmentRunModel,
    SalesSegmentVerdictModel,
)
from backend.features.sales.weekly_models import SalesWeeklyReportModel

__all__ = [
    "AdvertiserJudgementModel",
    "AdvertiserModel",
    "AgentDraftModel",
    "AgentSettingsModel",
    "AhrefsCapModel",
    "AhrefsKeySnapshotModel",
    "AuditLogModel",
    "AutoRoundModel",
    "AutoRoundSwitchModel",
    "CampaignModel",
    "CandidateMemoryModel",
    "CandidateModel",
    "ContactModel",
    "CrawlAlwaysSignalModel",
    "CrawlAlwaysSwitchModel",
    "CrawlBacklogModel",
    "CrawlDepthModel",
    "CrawlNightModel",
    "CrawlRunModel",
    "DomainModel",
    "DonorLoadHostModel",
    "DonorLoadModel",
    "DonorModel",
    "FormLetterModel",
    "HunterAccountSnapshotModel",
    "HunterCapModel",
    "JudgeBandModel",
    "JudgeNightModel",
    "LeadKommoModel",
    "LeadLetterModel",
    "LeadRedirectModel",
    "LlmCapModel",
    "MessageModel",
    "OutLinkModel",
    "OutgoingAttachmentModel",
    "QueueAutosendModel",
    "RecoveryCodeModel",
    "ReplyAttachmentModel",
    "ReplyModel",
    "RunCandidateModel",
    "RunModel",
    "RunSettingsModel",
    "RunVerdictModel",
    "SalesChainTemplateModel",
    "SalesDraftNoticeModel",
    "SalesHandoffModel",
    "SalesHypothesisModel",
    "SalesKbEntryModel",
    "SalesLeadModel",
    "SalesPlanHypothesisModel",
    "SalesPlanKeywordModel",
    "SalesPlanModel",
    "SalesSegmentCandidateModel",
    "SalesSegmentHelpModel",
    "SalesSegmentRunModel",
    "SalesSegmentVerdictModel",
    "SalesSettingsModel",
    "SalesStoplistModel",
    "SalesThreadModel",
    "SalesWeeklyReportModel",
    "SenderHealthModel",
    "SenderModel",
    "SendingDomainModel",
    "SupplierDonorModel",
    "SuppressionModel",
    "ThreadModel",
    "UsageRecordModel",
    "UserModel",
]
