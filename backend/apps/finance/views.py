"""Bounded, read-first finance operations API."""
from django.http import HttpResponse
from django.db.models import Count, Prefetch, Q
from django.utils.dateparse import parse_date
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.views import APIView

from apps.accounts.capabilities import has_capability
from apps.audit.services import log_action
from apps.core.approval_audit import ApprovalCategory, approval_decision_metadata
from apps.core.pagination import StandardPagination
from apps.core.permissions import HasCapability
from apps.core.responses import success_response

from .models import (
    ApprovalRequest, CashSession, Expense, ExpenseEvent, FinancialControlPolicy, FinancialLine,
    FinancialTransaction, Folio, FolioPosting, SupplierPaymentRequest,
)
from .serializers import (
    ApprovalRequestSerializer,
    ApprovalReviewSerializer,
    CashDropSerializer,
    CashSessionSerializer,
    ExpenseAccountingPrepareSerializer,
    ExpenseCreateSerializer,
    ExpenseHandoverCreateSerializer,
    ExpenseSettlementSerializer,
    JournalCreateSerializer,
    ExpenseDetailSerializer,
    ExpenseListSerializer,
    ExpensePaymentEvidenceSerializer,
    ExpenseReviewSerializer,
    FinancialControlPolicySerializer,
    FinancialTransactionDetailSerializer,
    FinancialTransactionSerializer,
    FolioPostingSerializer,
    FolioPostingVoidSerializer,
    FolioSerializer,
    PurchaseOrderPayableRaiseSerializer,
    ReconciliationCheckReviewReadSerializer,
    ReconciliationCheckReviewSerializer,
    SupplierPaymentCancelSerializer,
    SupplierPaymentExecuteSerializer,
    SupplierPaymentRequestCreateSerializer,
    SupplierPaymentRequestSerializer,
    SupplierPaymentReviewSerializer,
)
from .services.approval_service import review_approval
from .services.cash_session_service import review_cash_variance
from .services.expense_service import (
    attach_expense_payment_evidence,
    create_expense,
    create_expense_handover,
    post_expense,
    prepare_expense_for_approval,
    review_expense,
    settle_expense_payment,
    submit_expense,
)
from .services import folio_service
from .services.folio_service import folio_balance_queryset
from apps.core.utils import hotel_today

from .services.journal_service import chart_of_accounts, post_manual_journal, record_cash_drop
from .services.night_audit_service import accounts_receivable_aging, daily_reconciliation
from .services.procurement_payable_service import (
    purchase_order_payable_position,
    purchase_order_payables_index,
    raise_payable_from_purchase_order,
)
from .services.reconciliation_service import collect_checks, record_check_review
from .services.supplier_payment_service import (
    cancel_supplier_payment,
    execute_supplier_payment,
    propose_supplier_payment,
    review_supplier_payment,
    submit_supplier_payment,
    reverse_supplier_settlement,
)
from .services.statements_service import balance_sheet, cash_flow
from .services.reporting_service import financial_summary, summary_pdf_bytes, summary_xlsx_bytes


def _paginate(view, request, queryset, serializer_class):
    paginator = StandardPagination()
    page = paginator.paginate_queryset(queryset, request, view=view)
    return paginator.get_paginated_response(serializer_class(page, many=True).data)


def _parse_query_date(value, name):
    if not value:
        return None
    parsed = parse_date(value)
    if parsed is None:
        raise ValidationError({name: "Use ISO date format YYYY-MM-DD."})
    return parsed


@extend_schema(tags=["Admin · Finance"], summary="List guest folios with computed balances")
class FolioListView(APIView):
    permission_classes = [HasCapability]
    required_capability = "folio.view"

    def get(self, request):
        queryset = folio_balance_queryset(
            Folio.objects.select_related("guest", "booking", "stay").order_by("-opened_at", "-pk")
        )
        if status_value := request.query_params.get("status"):
            queryset = queryset.filter(status=status_value)
        if booking_reference := request.query_params.get("booking"):
            queryset = queryset.filter(booking__booking_reference=booking_reference)
        if stay_reference := request.query_params.get("stay"):
            queryset = queryset.filter(stay__reference=stay_reference)
        if search := request.query_params.get("search"):
            queryset = queryset.filter(
                Q(reference__icontains=search)
                | Q(guest__first_name__icontains=search)
                | Q(guest__last_name__icontains=search)
                | Q(guest__email__icontains=search)
            )
        return _paginate(self, request, queryset, FolioSerializer)


@extend_schema(tags=["Admin · Finance"], summary="Get one folio with a computed balance")
class FolioDetailView(APIView):
    permission_classes = [HasCapability]
    required_capability = "folio.view"

    def get(self, request, reference):
        folio = folio_balance_queryset(
            Folio.objects.select_related("guest", "booking", "stay").filter(reference=reference)
        ).first()
        if folio is None:
            raise NotFound("Folio not found.")
        return success_response(FolioSerializer(folio).data)


@extend_schema(tags=["Admin · Finance"], summary="List immutable statement postings for a folio")
class FolioPostingListView(APIView):
    permission_classes = [HasCapability]
    required_capability = "folio.view"

    def get(self, request, reference):
        if not Folio.objects.filter(reference=reference).exists():
            raise NotFound("Folio not found.")
        queryset = (
            FolioPosting.objects.filter(folio__reference=reference)
            .select_related("transaction", "line")
            .order_by("-business_date", "-created_at", "-pk")
        )
        return _paginate(self, request, queryset, FolioPostingSerializer)


@extend_schema(
    tags=["Admin · Finance"],
    request=FolioPostingVoidSerializer,
    summary="Void one posted folio entry through an approved reversal",
)
class FolioPostingVoidView(APIView):
    """Correct a posted folio entry without rewriting financial history.

    The guest's statement keeps the original entry and gains its offsetting
    reversal, so the balance, the audit trail and the reconciliation all agree.
    Two people are required unless the actor is an authorised override account
    (the same maker-checker rule every other sensitive money action uses), and
    a reason is mandatory.
    """

    permission_classes = [HasCapability]
    required_capability = "payment.refund.approve"

    def post(self, request, reference, pk):
        folio = Folio.objects.filter(reference=reference).first()
        if folio is None:
            raise NotFound("Folio not found.")
        posting = FolioPosting.objects.filter(pk=pk, folio=folio).first()
        if posting is None:
            raise NotFound("That entry does not belong to this folio.")
        serializer = FolioPostingVoidSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        reversal, created = folio_service.void_folio_posting(
            posting=posting, actor=request.user, reason=serializer.validated_data["reason"],
            allow_closed_folio=has_capability(request.user, "finance.controls.manage"),
            request=request,
        )
        return success_response(
            {
                "reversal_reference": reversal.reference,
                "created": created,
                "voided_posting_id": posting.pk,
                "folio_reference": folio.reference,
            },
            message="Folio entry voided; the reversal is on the guest's statement.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Finance"], summary="List immutable financial transactions")
class FinancialTransactionListView(APIView):
    permission_classes = [HasCapability]
    required_capability = "reports.financial.view"

    def get(self, request):
        queryset = (
            FinancialTransaction.objects.select_related("initiated_by", "approved_by")
            .annotate(line_count=Count("lines"))
            .order_by("-business_date", "-created_at", "-pk")
        )
        if transaction_type := request.query_params.get("type"):
            queryset = queryset.filter(type=transaction_type)
        if status_value := request.query_params.get("status"):
            queryset = queryset.filter(status=status_value)
        if reference := request.query_params.get("reference"):
            queryset = queryset.filter(Q(reference__icontains=reference) | Q(source_reference__icontains=reference))
        start = _parse_query_date(request.query_params.get("start"), "start")
        end = _parse_query_date(request.query_params.get("end"), "end")
        if start:
            queryset = queryset.filter(business_date__gte=start)
        if end:
            queryset = queryset.filter(business_date__lte=end)
        return _paginate(self, request, queryset, FinancialTransactionSerializer)


@extend_schema(tags=["Admin · Finance"], summary="Summarize posted ledger evidence by business date")
class FinancialSummaryReportView(APIView):
    permission_classes = [HasCapability]
    required_capability = "reports.financial.view"

    def get(self, request):
        data = financial_summary(
            start_date=_parse_query_date(request.query_params.get("start"), "start"),
            end_date=_parse_query_date(request.query_params.get("end"), "end"),
            currency=request.query_params.get("currency", "NGN"),
        )
        export = (request.query_params.get("export") or "").lower()
        if export == "xlsx":
            payload = summary_xlsx_bytes(data)
            response = HttpResponse(
                payload,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            response["Content-Disposition"] = (
                f'attachment; filename="jone-ledger-{data["start_date"]}_{data["end_date"]}.xlsx"'
            )
            return response
        if export == "pdf":
            payload = summary_pdf_bytes(data)
            response = HttpResponse(payload, content_type="application/pdf")
            response["Content-Disposition"] = (
                f'attachment; filename="jone-ledger-{data["start_date"]}_{data["end_date"]}.pdf"'
            )
            return response
        return success_response(data)


@extend_schema(tags=["Admin · Finance"], summary="Posted-ledger reconciliation checks")
class FinancialReconciliationView(APIView):
    permission_classes = [HasCapability]
    required_capability = "reports.financial.view"

    def get(self, request):
        data = financial_summary(
            start_date=_parse_query_date(request.query_params.get("start"), "start"),
            end_date=_parse_query_date(request.query_params.get("end"), "end"),
            currency=request.query_params.get("currency", "NGN"),
            audit_scans=True,
        )
        return success_response(data["reconciliation"])


@extend_schema(tags=["Admin · Finance"], summary="Get one immutable financial transaction")
class FinancialTransactionDetailView(APIView):
    permission_classes = [HasCapability]
    required_capability = "reports.financial.view"

    def get(self, request, reference):
        financial_transaction = (
            FinancialTransaction.objects.select_related("initiated_by", "approved_by", "reversal_of")
            .prefetch_related(
                Prefetch("lines", queryset=FinancialLine.objects.select_related("folio")),
                "reversals",
            )
            .annotate(line_count=Count("lines"))
            .filter(reference=reference)
            .first()
        )
        if financial_transaction is None:
            raise NotFound("Financial transaction not found.")
        return success_response(FinancialTransactionDetailSerializer(financial_transaction).data)


@extend_schema(tags=["Admin · Finance"], summary="List permitted cashier sessions")
class CashSessionListView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("cash_session.open", "cash_session.close", "reports.financial.view")
    require_any_capability = True

    def get(self, request):
        queryset = CashSession.objects.select_related("cashier", "opened_by", "closed_by").order_by("-opened_at", "-pk")
        # Financial-report viewers can reconcile every drawer. Other cashier
        # roles only see their own sessions, avoiding cross-cashier exposure.
        # Any caller can also pass ?mine=1 when resolving their own desk drawer
        # so an Admin/GM/Accountant never sees another cashier's OPEN drawer.
        mine = str(request.query_params.get("mine") or "").strip().lower() in {"1", "true", "yes"}
        if mine or not has_capability(request.user, "reports.financial.view"):
            queryset = queryset.filter(cashier=request.user)
        if status_value := request.query_params.get("status"):
            queryset = queryset.filter(status=status_value)
        return _paginate(self, request, queryset, CashSessionSerializer)


@extend_schema(tags=["Admin · Finance"], summary="List sensitive-money approval requests")
class ApprovalRequestListView(APIView):
    permission_classes = [HasCapability]
    required_capability = "payment.refund.approve"

    def get(self, request):
        queryset = ApprovalRequest.objects.select_related("requester", "reviewer", "financial_transaction").order_by("-created_at", "-pk")
        if status_value := request.query_params.get("status"):
            queryset = queryset.filter(status=status_value)
        if request_type := request.query_params.get("type"):
            queryset = queryset.filter(type=request_type)
        return _paginate(self, request, queryset, ApprovalRequestSerializer)


@extend_schema(tags=["Admin · Finance"], summary="Review a sensitive-money approval request")
class ApprovalReviewView(APIView):
    permission_classes = [HasCapability]
    required_capability = "payment.refund.approve"

    def post(self, request, reference):
        serializer = ApprovalReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        approval = ApprovalRequest.objects.filter(reference=reference).first()
        if approval is None:
            raise NotFound("Approval request not found.")
        if approval.type == ApprovalRequest.Type.CASH_VARIANCE:
            raise ValidationError({"reference": "Use the cash-session variance-review endpoint for this approval."})
        if approval.type == ApprovalRequest.Type.EXPENSE:
            raise ValidationError({"reference": "Use the expense review endpoint for this approval."})
        if approval.type == ApprovalRequest.Type.SUPPLIER_PAYMENT:
            raise ValidationError({
                "reference": "Use the supplier-payment review endpoint for this approval.",
            })
        approval = review_approval(approval=approval, reviewer=request.user, **serializer.validated_data)
        return success_response(ApprovalRequestSerializer(approval).data, message="Approval review recorded.")


@extend_schema(tags=["Admin · Finance"], summary="Review a material cashier variance and complete the drawer close")
class CashVarianceReviewView(APIView):
    permission_classes = [HasCapability]
    required_capability = "payment.refund.approve"

    def post(self, request, reference):
        serializer = ApprovalReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cash_session = CashSession.objects.filter(reference=reference).first()
        if cash_session is None:
            raise NotFound("Cash session not found.")
        cash_session = review_cash_variance(
            cash_session=cash_session,
            reviewer=request.user,
            **serializer.validated_data,
        )
        return success_response(CashSessionSerializer(cash_session).data, message="Cash variance review recorded.")


def _expense_queryset(*, detail=False):
    queryset = Expense.objects.select_related(
        "requested_by",
        "approved_by",
        "posted_by",
        "approval_request",
        "financial_transaction",
        "settlement_transaction",
        "paid_by",
        "prepared_by",
        "purchase_order",
        "cash_session",
    ).prefetch_related("supplier_payment_requests", "supplier_settlements__transaction")
    if detail:
        queryset = queryset.prefetch_related(
            Prefetch(
                "events",
                queryset=ExpenseEvent.objects.select_related("actor").order_by("created_at", "pk"),
            )
        )
    return queryset


@extend_schema(tags=["Admin · Finance"], summary="Create a Store Keeper expense handover")
class ExpenseHandoverCreateView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("expense.request", "expense.manage")
    require_any_capability = True

    def post(self, request):
        serializer = ExpenseHandoverCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        purchase_order = None
        if reference := data.get("purchase_order_reference"):
            from apps.inventory.models import PurchaseOrder

            purchase_order = PurchaseOrder.objects.filter(reference=reference).first()
            if purchase_order is None:
                raise NotFound("Purchase order not found.")
        expense, created = create_expense_handover(
            actor=request.user,
            category=data["category"],
            amount=data["amount"],
            incurred_on=data.get("incurred_on"),
            currency=data.get("currency", "NGN"),
            payee=data.get("payee", ""),
            supplier_reference=data.get("supplier_reference", ""),
            description=data.get("description", ""),
            notes=data.get("notes", ""),
            purchase_order=purchase_order,
            workflow_origin=Expense.WorkflowOrigin.STOREKEEPER,
            idempotency_key=f"expense-handover:{request.user.pk}:{data['idempotency_key']}",
            metadata={"source": "STOREKEEPER_HANDOVER", "ledger_effect": "none"},
        )
        if created:
            log_action(
                actor=request.user, action="EXPENSE_HANDOVER_CREATED", instance=expense,
                summary=f"Store Keeper handover {expense.reference} created as DRAFT",
                metadata={"reference": expense.reference, "amount": str(expense.amount)},
            )
        return success_response(
            ExpenseDetailSerializer(_expense_or_404(request, expense.reference, detail=True)).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Finance"], summary="Accountant prepares a handover for approval")
class ExpenseAccountingPrepareView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.manage"

    def patch(self, request, reference):
        expense = _expense_or_404(request, reference, detail=True)
        serializer = ExpenseAccountingPrepareSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        expense = prepare_expense_for_approval(
            expense=expense, actor=request.user, **serializer.validated_data
        )
        log_action(
            actor=request.user, action="EXPENSE_HANDOVER_PREPARED", instance=expense,
            summary=f"Expense handover {expense.reference} prepared for independent approval",
            metadata={"reference": expense.reference},
        )
        return success_response(ExpenseDetailSerializer(expense).data)


def _expense_or_404(request, reference, *, detail=False):
    expense = _expense_queryset(detail=detail).filter(reference=reference).first()
    if expense is None:
        raise NotFound("Expense not found.")
    if not (
        has_capability(request.user, "reports.financial.view")
        or has_capability(request.user, "expense.approve")
        or expense.requested_by_id == request.user.pk
    ):
        raise NotFound("Expense not found.")
    return expense


@extend_schema(tags=["Admin · Finance"], summary="List or create controlled expense drafts")
class ExpenseListCreateView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("expense.manage", "expense.approve")
    require_any_capability = True
    # Creation accepts an optional invoice/receipt file alongside the JSON
    # fields, so the front end can send one multipart request.
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        queryset = _expense_queryset()
        if not (
            has_capability(request.user, "reports.financial.view")
            or has_capability(request.user, "expense.approve")
        ):
            queryset = queryset.filter(requested_by=request.user)
        if status_value := request.query_params.get("status"):
            queryset = queryset.filter(status=status_value)
        if category := request.query_params.get("category"):
            queryset = queryset.filter(category__iexact=category)
        if request.query_params.get("queue") == "handover":
            queryset = queryset.filter(
                workflow_origin__in=(
                    Expense.WorkflowOrigin.STOREKEEPER,
                    Expense.WorkflowOrigin.PROCUREMENT_PAYMENT,
                ),
                status=Expense.Status.DRAFT,
            )
        start = _parse_query_date(request.query_params.get("start"), "start")
        end = _parse_query_date(request.query_params.get("end"), "end")
        if start:
            queryset = queryset.filter(incurred_on__gte=start)
        if end:
            queryset = queryset.filter(incurred_on__lte=end)
        return _paginate(
            self,
            request,
            queryset.order_by("-incurred_on", "-created_at", "-pk"),
            ExpenseListSerializer,
        )

    def post(self, request):
        if not has_capability(request.user, "expense.manage"):
            raise PermissionDenied("This user cannot create expense records.")
        serializer = ExpenseCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        cash_session = None
        if reference := data.get("cash_session_reference"):
            cash_session = CashSession.objects.filter(reference=reference).first()
            if cash_session is None:
                raise NotFound("Cash session not found.")
        key = f"expense:{request.user.pk}:{data['idempotency_key']}"
        expense, created = create_expense(
            actor=request.user,
            category=data["category"],
            amount=data["amount"],
            incurred_on=data.get("incurred_on"),
            payment_method=data["payment_method"],
            accounting_class=data["accounting_class"],
            currency=data.get("currency", "NGN"),
            payee=data.get("payee", ""),
            department=data.get("department", ""),
            supplier_reference=data.get("supplier_reference", ""),
            description=data.get("description", ""),
            receipt_url=data.get("receipt_url", ""),
            receipt_file=request.FILES.get("receipt_file") or request.FILES.get("receipt"),
            notes=data.get("notes", ""),
            idempotency_key=key,
            cash_session=cash_session,
        )
        if created:
            log_action(
                actor=request.user,
                action="EXPENSE_DRAFT_CREATED",
                instance=expense,
                request=request,
                metadata={"reference": expense.reference, "amount": str(expense.amount)},
            )
        detail = ExpenseDetailSerializer(
            _expense_or_404(request, expense.reference, detail=True)
        ).data
        return success_response(
            detail,
            message="Expense draft created." if created else "Existing expense draft returned.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class ExpenseDetailView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("expense.manage", "expense.approve")
    require_any_capability = True

    def get(self, request, reference):
        return success_response(
            ExpenseDetailSerializer(_expense_or_404(request, reference, detail=True)).data
        )


class ExpenseSubmitView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.manage"

    def post(self, request, reference):
        expense = submit_expense(
            expense=_expense_or_404(request, reference),
            actor=request.user,
        )
        log_action(
            actor=request.user,
            action="EXPENSE_SUBMITTED",
            instance=expense,
            request=request,
            metadata={"reference": expense.reference, "status": expense.status},
        )
        message = (
            "Expense submitted for independent approval."
            if expense.status == Expense.Status.SUBMITTED
            else "Expense approved under the active policy."
        )
        return success_response(
            ExpenseDetailSerializer(_expense_or_404(request, expense.reference, detail=True)).data,
            message=message,
        )


class ExpenseReviewView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.approve"

    def post(self, request, reference):
        serializer = ExpenseReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        before = _expense_queryset().filter(reference=reference).first()
        if before is None:
            raise NotFound("Expense not found.")
        expense = review_expense(
            expense=before,
            reviewer=request.user,
            **serializer.validated_data,
        )
        metadata = {"reference": expense.reference, "status": expense.status}
        approval_note = getattr(getattr(expense, "approval_request", None), "review_note", "")
        metadata.update(approval_decision_metadata(
            category=ApprovalCategory.EXPENSE, reference=expense.reference,
            initiated_by=before.requested_by, decided_by=request.user,
            previous_status=before.status, new_status=expense.status,
            note=approval_note or serializer.validated_data.get("review_note", ""),
        ))
        log_action(
            actor=request.user,
            action="EXPENSE_REVIEWED",
            instance=expense,
            request=request,
            metadata=metadata,
        )
        return success_response(
            ExpenseDetailSerializer(_expense_or_404(request, expense.reference, detail=True)).data,
            message="Expense approved."
            if expense.status == Expense.Status.APPROVED
            else "Expense rejected.",
        )


class ExpensePostView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.manage"

    def post(self, request, reference):
        expense, created = post_expense(
            expense=_expense_or_404(request, reference),
            actor=request.user,
        )
        if created:
            log_action(
                actor=request.user,
                action="EXPENSE_POSTED",
                instance=expense,
                request=request,
                metadata={
                    "reference": expense.reference,
                    "financial_transaction": expense.financial_transaction.reference,
                },
            )
        return success_response(
            ExpenseDetailSerializer(_expense_or_404(request, expense.reference, detail=True)).data,
            message="Expense posted to the immutable ledger."
            if created
            else "Expense was already posted.",
        )


@extend_schema(tags=["Admin · Finance"], summary="Record that a posted on-account expense has been paid to the supplier")
class ExpenseSettlePaymentView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.manage"
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def post(self, request, reference):
        serializer = ExpenseSettlementSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        cash_session = None
        if ref := data.get("cash_session_reference"):
            cash_session = CashSession.objects.filter(reference=ref).first()
            if cash_session is None:
                raise NotFound("Cash session not found.")
        expense, created = settle_expense_payment(
            expense=_expense_or_404(request, reference),
            actor=request.user,
            method=data["method"],
            payment_reference=data.get("payment_reference", ""),
            cash_session=cash_session,
            receipt_url=data.get("receipt_url", ""),
            receipt_file=request.FILES.get("receipt"),
            paid_on=data.get("paid_on"),
            amount=data.get("amount"),
            idempotency_key=data.get("idempotency_key", ""),
        )
        if created:
            log_action(
                actor=request.user,
                action="EXPENSE_SUPPLIER_PAID",
                instance=expense,
                request=request,
                metadata={"reference": expense.reference, "method": data["method"],
                          "payment_reference": data.get("payment_reference", "")},
            )
        return success_response(
            ExpenseDetailSerializer(_expense_or_404(request, expense.reference, detail=True)).data,
            message=("Supplier payment recorded; the payable is fully settled." if expense.paid_at
                     else "Supplier instalment recorded; a balance remains.")
            if created
            else "The existing payment was returned; no money was posted again.",
        )


@extend_schema(
    tags=["Admin · Finance"],
    summary="Attach the receipt for a supplier payment that has already been made",
)
class ExpensePaymentEvidenceView(APIView):
    """Store transfer-receipt evidence without posting a ledger entry.

    A bank/cash/card expense already credits its tender account when it is
    posted, so there is nothing left to settle. This endpoint records the proof
    the desk holds (receipt file or link, reference, date paid) on that expense.
    An on-account expense that is still unpaid must be settled through
    ``/settle-payment/`` instead, and this endpoint says so rather than
    recording evidence for a payment that has not happened.
    """

    permission_classes = [HasCapability]
    required_capability = "expense.manage"
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def post(self, request, reference):
        serializer = ExpensePaymentEvidenceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        expense, _ = attach_expense_payment_evidence(
            expense=_expense_or_404(request, reference),
            actor=request.user,
            payment_reference=data.get("payment_reference", ""),
            receipt_url=data.get("receipt_url", ""),
            receipt_file=request.FILES.get("receipt"),
            paid_on=data.get("paid_on"),
        )
        log_action(
            actor=request.user,
            action="EXPENSE_PAYMENT_EVIDENCE_ADDED",
            instance=expense,
            request=request,
            metadata={
                "reference": expense.reference,
                "payment_method": expense.payment_method,
                "payment_reference": data.get("payment_reference", ""),
                "has_file": bool(request.FILES.get("receipt")),
            },
        )
        return success_response(
            ExpenseDetailSerializer(_expense_or_404(request, expense.reference, detail=True)).data,
            message=(
                "Payment receipt recorded. The expense is already settled in the ledger, "
                "so no new posting was made."
            ),
        )


@extend_schema(tags=["Admin · Finance"], summary="List effective-dated finance control policies")
class FinancialControlPolicyListCreateView(APIView):
    permission_classes = [HasCapability]
    required_capability = "finance.controls.manage"

    def get(self, request):
        queryset = FinancialControlPolicy.objects.all().order_by("-effective_from", "-pk")
        return _paginate(self, request, queryset, FinancialControlPolicySerializer)

    def post(self, request):
        serializer = FinancialControlPolicySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        policy = serializer.save()
        log_action(
            actor=request.user,
            action="FINANCE_CONTROL_POLICY_CREATED",
            instance=policy,
            metadata={"effective_from": policy.effective_from.isoformat(), "policy_name": policy.name},
            request=request,
            summary=f"Finance control policy {policy.name} created",
        )
        return success_response(
            FinancialControlPolicySerializer(policy).data,
            message="Effective-dated finance control policy created.",
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Admin · Finance"], summary="Night audit and daily flash for one business day")
class NightAuditView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("reports.financial.view", "expense.approve")
    require_any_capability = True

    def get(self, request):
        business_date = _parse_query_date(request.query_params.get("date"), "date")
        return success_response(daily_reconciliation(business_date=business_date))


@extend_schema(tags=["Admin · Finance"], summary="Aged guest receivables from the posted guest-receivable control account")
class AccountsReceivableAgingView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("reports.financial.view", "expense.approve")
    require_any_capability = True

    def get(self, request):
        as_of = _parse_query_date(request.query_params.get("as_of"), "as_of")
        currency = str(request.query_params.get("currency") or "NGN").upper()
        if len(currency) != 3 or not currency.isalpha():
            raise ValidationError({"currency": "Use a three-letter ISO currency code."})
        return success_response(accounts_receivable_aging(as_of=as_of, currency=currency))


@extend_schema(tags=["Admin · Finance"], summary="Balance sheet as of a date, from the posted ledger")
class BalanceSheetView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("reports.financial.view", "expense.approve")
    require_any_capability = True

    def get(self, request):
        as_of = _parse_query_date(request.query_params.get("as_of"), "as_of")
        return success_response(balance_sheet(as_of=as_of))


@extend_schema(tags=["Admin · Finance"], summary="Cash-flow statement for a period, reconciled to cash balances")
class CashFlowView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("reports.financial.view", "expense.approve")
    require_any_capability = True

    def get(self, request):
        end = _parse_query_date(request.query_params.get("end"), "end") or hotel_today()
        start = _parse_query_date(request.query_params.get("start"), "start") or end.replace(day=1)
        return success_response(cash_flow(start=start, end=end))


@extend_schema(tags=["Admin · Finance"], summary="Chart of accounts available to manual journals")
class ChartOfAccountsView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.approve"

    def get(self, request):
        return success_response({"accounts": chart_of_accounts()})


@extend_schema(tags=["Admin · Finance"], summary="Post a balanced manual journal entry")
class ManualJournalView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.approve"

    def post(self, request):
        serializer = JournalCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        financial_transaction, created = post_manual_journal(
            actor=request.user,
            lines=data["lines"],
            narrative=data["narrative"],
            business_date=data.get("business_date"),
            source_reference=data.get("source_reference", ""),
            idempotency_key=data["idempotency_key"],
        )
        if created:
            log_action(
                actor=request.user,
                action="MANUAL_JOURNAL_POSTED",
                instance=financial_transaction,
                request=request,
                metadata={"reference": financial_transaction.reference, "narrative": data["narrative"]},
            )
        return success_response(
            FinancialTransactionSerializer(financial_transaction).data,
            message="Journal posted." if created else "Existing journal returned.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Finance"], summary="Record a cash safe drop for an open cash session")
class CashSessionDropView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("cash_session.open", "cash_session.close")
    require_any_capability = True

    def post(self, request, reference):
        serializer = CashDropSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cash_session = CashSession.objects.filter(reference=reference).first()
        if cash_session is None:
            raise NotFound("Cash session not found.")
        movement = record_cash_drop(
            cash_session=cash_session,
            actor=request.user,
            amount=serializer.validated_data["amount"],
            notes=serializer.validated_data.get("notes", ""),
        )
        log_action(
            actor=request.user,
            action="CASH_SAFE_DROP_RECORDED",
            instance=cash_session,
            request=request,
            metadata={"reference": cash_session.reference, "amount": str(movement.amount)},
        )
        cash_session.refresh_from_db()
        return success_response(
            CashSessionSerializer(cash_session).data,
            message="Cash drop recorded; expected cash updated.",
            status=status.HTTP_201_CREATED,
        )


# ---------------------------------------------------------------------------
# Accounting agent: unresolved reconciliation checks (drill-down + review)
# ---------------------------------------------------------------------------
def _finance_reader(request):
    """Who may read the reconciliation pack.

    The same pair the night audit already requires. ``expense.manage`` alone is
    deliberately not enough for reading: the capability matrix also grants it to
    cashiers and waiters, and this payload carries guest names and folio
    balances. A cashier who cannot read the pack cannot be shown it.
    """
    return has_capability(request.user, "reports.financial.view") or has_capability(
        request.user, "expense.approve"
    )


@extend_schema(
    tags=["Admin · Finance"],
    summary="Reconciliation checks for a business date, with the underlying records",
)
class ReconciliationCheckListView(APIView):
    """Every reconciliation condition for one business date, drillable.

    The Accounting screen's "N unresolved room or billing checks" line is
    rendered from this payload, so the number and the records behind it can
    never disagree. ``summary`` splits room/billing from cash-drawer and
    procurement conditions instead of lumping them into one count.
    """

    permission_classes = [HasCapability]
    required_capabilities = ("reports.financial.view", "expense.approve")
    require_any_capability = True

    def get(self, request):
        business_date = _parse_query_date(request.query_params.get("date"), "date") or hotel_today()
        category = (request.query_params.get("category") or "").strip().upper() or None
        include_dismissed = (request.query_params.get("include_dismissed") or "true").lower() != "false"
        payload = collect_checks(business_date=business_date, include_dismissed=include_dismissed)
        if category:
            payload["checks"] = [row for row in payload["checks"] if row["category"] == category]
            payload["resolved_reviews"] = [row for row in payload["resolved_reviews"] if row["category"] == category]
            payload["summary"]["filtered_category"] = category
        return success_response(payload)


@extend_schema(
    tags=["Admin · Finance"],
    summary="Record an accountant's decision about one reconciliation check",
)
class ReconciliationCheckReviewView(APIView):
    """Acknowledge, dismiss or escalate a check, with the reason kept forever.

    Dismissing is allowed — some flagged conditions really are explained — but
    it requires a written reason, it is append-only, and it never edits the
    ledger, the folio, the drawer or the payment the check is about.
    """

    permission_classes = [HasCapability]
    required_capabilities = ("expense.manage", "expense.approve")
    require_any_capability = True

    def post(self, request, check_id):
        serializer = ReconciliationCheckReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        business_date = data.get("business_date") or _parse_query_date(
            request.query_params.get("date"), "date",
        ) or hotel_today()
        review, check = record_check_review(
            check_id=check_id,
            business_date=business_date,
            decision=data["decision"],
            note=data["note"],
            actor=request.user,
        )
        log_action(
            actor=request.user,
            action="RECONCILIATION_CHECK_REVIEWED",
            instance=None,
            request=request,
            summary=f"Reconciliation check {check['type']} on {check['object_reference']} {data['decision'].lower()}",
            metadata={
                "check_id": check["check_id"],
                "check_type": check["type"],
                "category": check["category"],
                "object_reference": check["object_reference"],
                "business_date": business_date.isoformat(),
                "decision": data["decision"],
                "amount": check["amount"],
            },
        )
        payload = success_response(
            {
                "review": ReconciliationCheckReviewReadSerializer(review).data,
                "check": check,
                "summary": collect_checks(business_date=business_date)["summary"],
            },
            message="Review recorded. The underlying records were not changed.",
            status=status.HTTP_201_CREATED,
        )
        return payload


# ---------------------------------------------------------------------------
# Accounting agent: purchase-order hand-off and supplier payables
# ---------------------------------------------------------------------------
@extend_schema(
    tags=["Admin · Finance"],
    summary="Payable position of submitted purchase orders (read-only)",
)
class PurchaseOrderPayableListView(APIView):
    """What Accounting owes per purchase order, derived from receipts and payables.

    Read-only. The purchase orders themselves come from the procurement
    accounting hand-off endpoint; this joins them onto the payables so the
    Accounting screen can show, for one order: what arrived, what was billed,
    what is still unpaid, and whether a payable may still be raised.
    """

    permission_classes = [HasCapability]
    required_capabilities = ("reports.financial.view", "expense.approve", "procurement.approve")
    require_any_capability = True

    def get(self, request):
        raw = (request.query_params.get("references") or request.query_params.get("reference") or "").strip()
        references = [value for value in raw.split(",") if value] if raw else None
        if references is not None and len(references) > 200:
            raise ValidationError({"references": "Ask for at most 200 purchase orders at a time."})
        index = purchase_order_payables_index(references=references)
        # Additive Accounting-page position. ``purchase_orders`` and ``count``
        # keep their exact existing shape for every other consumer.
        return success_response({
            "purchase_orders": index,
            "count": len(index),
            "position": purchase_order_payable_position(index, as_of=hotel_today()),
        })


@extend_schema(
    tags=["Admin · Finance"],
    summary="Raise the supplier payable for the goods received on a purchase order",
)
class PurchaseOrderPayableCreateView(APIView):
    """Turn a received purchase order into a supplier payable (on account).

    The payable is created as a controlled expense DRAFT-able document and
    travels through the existing submit -> approve -> post workflow; nothing is
    posted here. The amount is capped at the value actually received and one
    payable per order is enforced by the database.
    """

    permission_classes = [HasCapability]
    required_capabilities = ("expense.manage", "reports.financial.view")

    def post(self, request, reference):
        from apps.inventory.models import PurchaseOrder

        serializer = PurchaseOrderPayableRaiseSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        purchase_order = PurchaseOrder.objects.filter(reference=reference).first()
        if purchase_order is None:
            raise NotFound("Purchase order not found.")
        key = f"payable:{request.user.pk}:{data['idempotency_key']}"
        expense, created = raise_payable_from_purchase_order(
            purchase_order=purchase_order,
            actor=request.user,
            amount=data.get("amount"),
            category=data.get("category", ""),
            notes=data.get("notes", ""),
            accounting_class=data["accounting_class"],
            idempotency_key=key,
        )
        if created:
            log_action(
                actor=request.user,
                action="PURCHASE_ORDER_PAYABLE_RAISED",
                instance=expense,
                request=request,
                summary=f"Supplier payable {expense.reference} raised from purchase order {purchase_order.reference}",
                metadata={
                    "expense_reference": expense.reference,
                    "purchase_order": purchase_order.reference,
                    "amount": str(expense.amount),
                },
            )
        return success_response(
            ExpenseDetailSerializer(_expense_or_404(request, expense.reference, detail=True)).data,
            message=(
                "Supplier payable raised. Submit it for approval, then post it — nothing has been paid yet."
                if created
                else "Existing payable returned."
            ),
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# Accounting agent: supplier payment requests
# ---------------------------------------------------------------------------
def _supplier_payment_queryset():
    return SupplierPaymentRequest.objects.select_related(
        "expense", "expense__purchase_order", "expense__approval_request",
        "requested_by", "reviewed_by", "executed_by", "cancelled_by",
        "approval_request", "settlement_transaction",
    )


def _supplier_payment_visible_to(request, queryset):
    """Object-level visibility, mirroring the expense list rule.

    A reader with financial visibility sees every payment request. Anyone else
    sees only their own, so a cashier can follow the payment they proposed
    without being shown the hotel's other supplier money.
    """
    if _finance_reader(request):
        return queryset
    return queryset.filter(
        Q(requested_by=request.user) | Q(expense__requested_by=request.user)
    )


def _supplier_payment_or_404(request, reference):
    queryset = _supplier_payment_visible_to(request, _supplier_payment_queryset()).filter(reference=reference)
    payment_request = queryset.first()
    if payment_request is None:
        raise NotFound("Supplier payment request not found.")
    return payment_request


@extend_schema(tags=["Admin · Finance"], summary="List or propose supplier payment requests")
class SupplierPaymentRequestListCreateView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("expense.manage", "expense.approve")
    require_any_capability = True

    def get(self, request):
        queryset = _supplier_payment_visible_to(request, _supplier_payment_queryset())
        if status_value := request.query_params.get("status"):
            queryset = queryset.filter(status=status_value)
        if expense_reference := request.query_params.get("expense"):
            queryset = queryset.filter(expense__reference=expense_reference)
        return _paginate(self, request, queryset.order_by("-created_at", "-pk"), SupplierPaymentRequestSerializer)

    def post(self, request):
        serializer = SupplierPaymentRequestCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        expense = _expense_or_404(request, data["expense_reference"])
        payment_request, created = propose_supplier_payment(
            expense=expense,
            actor=request.user,
            method=data["method"],
            amount=data.get("amount"),
            payment_reference=data.get("payment_reference", ""),
            paid_on=data.get("paid_on"),
            notes=data.get("notes", ""),
            idempotency_key=f"supplier-payment:{request.user.pk}:{data['idempotency_key']}",
        )
        if created:
            log_action(
                actor=request.user,
                action="SUPPLIER_PAYMENT_PROPOSED",
                instance=expense,
                request=request,
                summary=f"Supplier payment request {payment_request.reference} proposed for {expense.reference}",
                metadata={
                    "supplier_payment_request": payment_request.reference,
                    "expense_reference": expense.reference,
                    "amount": str(payment_request.amount),
                    "method": payment_request.method,
                },
            )
        return success_response(
            SupplierPaymentRequestSerializer(payment_request).data,
            message="Supplier payment proposed. Submit it for approval next." if created else "Existing request returned.",
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(tags=["Admin · Finance"], summary="Get one supplier payment request")
class SupplierPaymentRequestDetailView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("expense.manage", "expense.approve")
    require_any_capability = True

    def get(self, request, reference):
        return success_response(SupplierPaymentRequestSerializer(_supplier_payment_or_404(request, reference)).data)


@extend_schema(tags=["Admin · Finance"], summary="Submit a proposed supplier payment for approval")
class SupplierPaymentRequestSubmitView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.manage"

    def post(self, request, reference):
        payment_request = submit_supplier_payment(
            request=_supplier_payment_or_404(request, reference), actor=request.user,
        )
        log_action(
            actor=request.user, action="SUPPLIER_PAYMENT_SUBMITTED", instance=payment_request.expense, request=request,
            metadata={"supplier_payment_request": payment_request.reference, "status": payment_request.status},
        )
        return success_response(
            SupplierPaymentRequestSerializer(payment_request).data,
            message=(
                "Submitted for independent approval."
                if payment_request.status == SupplierPaymentRequest.Status.SUBMITTED
                else "Approved under the active policy (below the approval threshold)."
            ),
        )


@extend_schema(tags=["Admin · Finance"], summary="Approve or reject a submitted supplier payment")
class SupplierPaymentRequestReviewView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.approve"

    def post(self, request, reference):
        serializer = SupplierPaymentReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payment_request = review_supplier_payment(
            request=_supplier_payment_or_404(request, reference),
            reviewer=request.user,
            **serializer.validated_data,
        )
        log_action(
            actor=request.user, action="SUPPLIER_PAYMENT_REVIEWED", instance=payment_request.expense, request=request,
            metadata={"supplier_payment_request": payment_request.reference, "status": payment_request.status},
        )
        return success_response(
            SupplierPaymentRequestSerializer(payment_request).data,
            message=(
                "Supplier payment approved."
                if payment_request.status == SupplierPaymentRequest.Status.APPROVED
                else "Supplier payment rejected."
                if payment_request.status == SupplierPaymentRequest.Status.REJECTED
                else "Review recorded."
            ),
        )


@extend_schema(tags=["Admin · Finance"], summary="Execute an approved supplier payment exactly once")
class SupplierPaymentRequestExecuteView(APIView):
    permission_classes = [HasCapability]
    required_capability = "expense.manage"
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def post(self, request, reference):
        serializer = SupplierPaymentExecuteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        cash_session = None
        if ref := data.get("cash_session_reference"):
            cash_session = CashSession.objects.filter(reference=ref).first()
            if cash_session is None:
                raise NotFound("Cash session not found.")
        payment_request, expense = execute_supplier_payment(
            request=_supplier_payment_or_404(request, reference),
            actor=request.user,
            cash_session=cash_session,
            receipt_url=data.get("receipt_url", ""),
            receipt_file=request.FILES.get("receipt"),
        )
        log_action(
            actor=request.user,
            action="SUPPLIER_PAYMENT_EXECUTED",
            instance=payment_request.expense,
            request=request,
            summary=f"Supplier payment {payment_request.reference} executed for {payment_request.expense.reference}",
            metadata={
                "supplier_payment_request": payment_request.reference,
                "expense_reference": payment_request.expense.reference,
                "amount": str(payment_request.amount),
                "settlement_transaction": (
                    payment_request.settlement_transaction.reference
                    if payment_request.settlement_transaction_id else ""
                ),
            },
        )
        return success_response(
            SupplierPaymentRequestSerializer(payment_request).data,
            message=(
                "Payment executed and the payable released."
                if expense is not None
                else "This payment request was already executed; nothing further was posted."
            ),
        )


@extend_schema(tags=["Admin · Finance"], summary="Cancel a supplier payment request that has not been executed")
class SupplierPaymentRequestCancelView(APIView):
    permission_classes = [HasCapability]
    required_capabilities = ("expense.manage", "expense.approve")
    require_any_capability = True

    def post(self, request, reference):
        serializer = SupplierPaymentCancelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payment_request = cancel_supplier_payment(
            request=_supplier_payment_or_404(request, reference),
            actor=request.user,
            reason=serializer.validated_data["reason"],
        )
        log_action(
            actor=request.user, action="SUPPLIER_PAYMENT_CANCELLED", instance=payment_request.expense, request=request,
            metadata={
                "supplier_payment_request": payment_request.reference,
                "reason": payment_request.cancel_reason,
            },
        )
        return success_response(
            SupplierPaymentRequestSerializer(payment_request).data,
            message="Payment request cancelled. Nothing was paid.",
        )


@extend_schema(tags=["Admin · Finance"], summary="Reverse an executed supplier payment (Accounting)")
class SupplierSettlementReverseView(APIView):
    """Controlled reversal: posts a VOID, reopens AP, keeps every original row."""

    permission_classes = [HasCapability]
    required_capability = "expense.approve"

    def post(self, request, reference):
        result = reverse_supplier_settlement(
            reference=reference, actor=request.user,
            reason=str(request.data.get("reason") or ""),
        )
        log_action(
            actor=request.user, action="SUPPLIER_SETTLEMENT_REVERSED",
            instance=FinancialTransaction.objects.filter(reference=reference).first(),
            request=request,
            metadata={"reversal_reference": result["reference"],
                      "expense_reference": result.get("expense_reference", ""),
                      "reason": str(request.data.get("reason") or "")[:500]},
        )
        return success_response(result, message="Supplier payment reversed; the payable is open again.",
                                status=status.HTTP_201_CREATED if result.get("created") else status.HTTP_200_OK)
