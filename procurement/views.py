import logging
from reportlab.platypus import (
    SimpleDocTemplate,
    Table,
    TableStyle,
    Paragraph,
    Spacer
)

from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.pagesizes import A4
from rest_framework import viewsets, status
from rest_framework.permissions import IsAuthenticated
from access_control.permissions import RBACPermission
from rest_framework.decorators import action
from rest_framework.response import Response
from django.db import transaction
from django.http import HttpResponse, FileResponse
from django.utils import timezone
from datetime import datetime, date
import json
from io import BytesIO
import openpyxl

logger = logging.getLogger(__name__)


from .models import Indent, PurchaseOrder, Invoice, RFQ, Budget, Expense, PaymentProposal, Quotation, ItemCategory
from .serializers import (
    IndentSerializer, PurchaseOrderSerializer, InvoiceSerializer,
    RFQSerializer, BudgetSerializer, ExpenseSerializer, PaymentProposalSerializer, QuotationSerializer,
    ItemCategorySerializer
)
from utils.exporter import export_data
from utils.importer import parse_uploaded_file
from utils.db_logger import log_export, log_import_start, log_import_failed_row, log_import_end
from utils.site_isolation import SiteIsolationMixin
from vendors.models import Vendor

class IndentViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    queryset = Indent.objects.all().order_by('-created_at')
    serializer_class = IndentSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    def get_queryset(self):
        user = self.request.user
        queryset = super().get_queryset().order_by('-created_at')

        # Enforce Self-level access scope dynamically from RBAC Role configuration
        if user.role != 'super_admin':
            try:
                from access_control.models import Role
                role_obj = Role.objects.filter(role_name=user.role).first()
                if role_obj and role_obj.access_level == 'Self':
                    return queryset.filter(created_by=user.email)
            except Exception:
                pass

        approvals_only = self.request.query_params.get('approvals_only') == 'true'
        if approvals_only:
            if user.role == 'super_admin':
                return queryset.exclude(status__in=['draft', 'approved', 'rejected'])
            from workflows.models import WorkflowStep
            from workflows.engine import can_user_action_step
            pending_steps = WorkflowStep.objects.select_related('instance').filter(
                instance__module='indents', status='pending'
            )
            eligible_ids = [s.instance.entity_id for s in pending_steps if can_user_action_step(user, s)]
            return queryset.filter(id__in=eligible_ids)

        return queryset

    def perform_create(self, serializer):
        # Idempotency check: prevent duplicate submissions with identical details within 5 seconds
        from django.utils import timezone
        import datetime
        from rest_framework.exceptions import ValidationError
        
        tower = serializer.validated_data.get('tower')
        floor = serializer.validated_data.get('floor')
        category = serializer.validated_data.get('category')
        estimated_cost = serializer.validated_data.get('estimated_cost')
        
        last_submitted = Indent.objects.filter(
            created_by=self.request.user.email,
            tower=tower,
            floor=floor,
            category=category,
            estimated_cost=estimated_cost,
            created_at__gte=timezone.now() - datetime.timedelta(seconds=5)
        ).first()
        
        if last_submitted:
            raise ValidationError("A duplicate request with identical details was submitted very recently.")

        status_val = self.request.data.get('status', 'draft')

        user = self.request.user
        extra_kwargs = {'status': status_val, 'created_by': user.email}
        if user.role != 'super_admin':
            profile = getattr(user, 'profile', None)
            if profile and profile.site_id:
                extra_kwargs['site_id'] = profile.site_id
        else:
            req_site = self.request.data.get('site_id') or self.request.data.get('site')
            if req_site:
                extra_kwargs['site_id'] = req_site
        serializer.save(**extra_kwargs)

    @action(detail=True, methods=['post'], url_path='inventory-check')
    def inventory_check(self, request, pk=None):
        try:
            indent = self.get_object()
            # Allow super admin or any role with inventory/indent management permissions
            from access_control.permissions import check_user_feature_permission
            can_verify = (
                request.user.role == 'super_admin' or
                getattr(request.user, 'is_staff', False) or
                request.user.role in ('admin', 'client_admin') or
                check_user_feature_permission(request.user, 'procurement:inventory', 'edit') or
                check_user_feature_permission(request.user, 'procurement:indents', 'edit') or
                check_user_feature_permission(request.user, 'procurement:inventory', 'approve')
            )
            if not can_verify:
                return Response({'error': 'You do not have permission to perform inventory verification.'}, status=status.HTTP_403_FORBIDDEN)
                
            status_val = request.data.get('inventory_status')
            recommendation = request.data.get('inventory_recommendation', '')
            
            if status_val not in ('fully_available', 'partially_available', 'not_available'):
                return Response({'error': 'Invalid inventory status'}, status=status.HTTP_400_BAD_REQUEST)
                
            indent.inventory_status = status_val
            indent.inventory_recommendation = recommendation

            if status_val == 'fully_available':
                from django.utils import timezone
                from workflows.models import WorkflowInstance, WorkflowStep

                instance = WorkflowInstance.objects.filter(module='indents', entity_id=str(indent.id)).first()
                if instance:
                    WorkflowStep.objects.filter(
                        instance=instance,
                        status__in=['pending', 'queued', 'escalated']
                    ).update(
                        status='cancelled',
                        comments='Cancelled automatically: items are fully available in stock.'
                    )
                    instance.status = 'cancelled'
                    instance.save(update_fields=['status'])

                indent.status = 'fulfilled_from_stock'
                indent.current_approver = None
                indent.next_role = None
                history = list(indent.workflow_history or [])
                history.append({
                    'user': request.user.email,
                    'role': getattr(request.user, 'role', ''),
                    'action': 'Fulfilled From Stock',
                    'comments': recommendation or 'Items are fully available in stock. Procurement approval flow cancelled.',
                    'timestamp': timezone.now().isoformat(),
                })
                indent.workflow_history = history

            indent.save()
            
            serializer = self.get_serializer(indent)
            return Response(serializer.data)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'])
    def metrics(self, request):
        try:
            total = Indent.objects.count()
            pending_store_keeper = Indent.objects.filter(status='pending_store_keeper').count()
            pending_procurement = Indent.objects.filter(status='pending_procurement_manager').count()
            pending_facility = Indent.objects.filter(status='pending_facility_manager').count()
            approved = Indent.objects.filter(status='approved').count()
            rejected = Indent.objects.filter(status='rejected').count()

            return Response({
                'total': total,
                'pending_store_keeper': pending_store_keeper,
                'pending_procurement': pending_procurement,
                'pending_facility': pending_facility,
                'approved': approved,
                'rejected': rejected
            })
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class PurchaseOrderViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    queryset = PurchaseOrder.objects.all().order_by('-created_at')
    serializer_class = PurchaseOrderSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            instance.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except Exception as e:
            import traceback
            traceback.print_exc()
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def create(self, request, *args, **kwargs):
        print("REQUEST DATA", request.data)
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            print("SERIALIZER ERRORS", serializer.errors)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def update(self, request, *args, **kwargs):
        print("REQUEST DATA", request.data)
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        if not serializer.is_valid():
            print("SERIALIZER ERRORS", serializer.errors)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(serializer.data)

    def perform_create(self, serializer):
        instance = self._calculate_and_save(serializer)
        # Only email the vendor if the PO is fully approved (e.g., when created directly from an approved RFQ).
        # Otherwise, the workflow engine will email the vendor upon final internal approval.
        if instance and instance.status == 'approved':
            import threading
            from utils.email_helper import send_po_creation_email
            threading.Thread(target=send_po_creation_email, args=(instance,)).start()

    def perform_update(self, serializer):
        self._calculate_and_save(serializer)

    def _calculate_and_save(self, serializer):
        from decimal import Decimal
        items = self.request.data.get('items', [])
        subtotal = Decimal('0.00')
        processed_items = []
        for item in items:
            qty = Decimal(str(item.get('quantity', item.get('qty', 1))))
            rate = Decimal(str(item.get('rate', 0)))
            amount = qty * rate
            processed_items.append({
                'itemName': item.get('itemName') or item.get('item_name') or 'Item',
                'description': item.get('description') or '',
                'quantity': float(qty),
                'uom': item.get('uom') or 'Nos',
                'rate': float(rate),
                'amount': float(amount),
                'deliveredQty': float(item.get('deliveredQty', 0)),
                'balanceQty': float(item.get('balanceQty', qty))
            })
            subtotal += amount
        
        gst_percent = Decimal('18')
        taxes = subtotal * (gst_percent / Decimal('100'))
        retention_val = Decimal(str(self.request.data.get('retention_percent', 0)))
        retention_amount = subtotal * (retention_val / Decimal('100'))
        net_value = subtotal + taxes - retention_amount
        
        linked_rfq = self.request.data.get('linked_rfq')
        status_val = self.request.data.get('status')
        
        save_kwargs = {
            'items': processed_items,
            'total_value': subtotal,
            'taxes': taxes,
            'net_value': net_value,
            'retention_percent': int(retention_val)
        }
        
        user = self.request.user
        profile = getattr(user, 'profile', None)
        if profile and profile.site_id:
            save_kwargs['site_id'] = profile.site_id
        elif getattr(user, 'role', None) == 'super_admin':
            req_site = self.request.data.get('site_id') or self.request.data.get('site')
            if req_site:
                save_kwargs['site_id'] = req_site
        
        if linked_rfq and status_val != 'draft':
            save_kwargs.update({
                'status': 'approved',
                'current_approver': None,
                'next_role': None,
                'approval_level': 0,
                'approved_by': self.request.user.email,
                'approved_at': timezone.now()
            })
            
        return serializer.save(**save_kwargs)

    @action(detail=True, methods=['post'], url_path='duplicate')
    def duplicate(self, request, pk=None):
        try:
            order = self.get_object()
            new_id = f"PO-{int(datetime.now().timestamp())}"
            new_order = PurchaseOrder.objects.create(
                id=new_id,
                type=order.type,
                vendor=order.vendor,
                vendor_name=order.vendor_name,
                linked_rfq=order.linked_rfq,
                items=order.items,
                total_value=order.total_value,
                taxes=order.taxes,
                net_value=order.net_value,
                retention_percent=order.retention_percent,
                milestones=order.milestones,
                start_date=order.start_date,
                end_date=order.end_date,
                tower=order.tower,
                category=order.category,
                attachments=order.attachments,
                status='draft'
            )
            serializer = self.get_serializer(new_order)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'], url_path='archive')
    def archive(self, request, pk=None):
        try:
            order = self.get_object()
            order.status = 'archived'
            order.save()
            serializer = self.get_serializer(order)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'], url_path='close')
    def close(self, request, pk=None):
        try:
            order = self.get_object()
            order.status = 'closed'
            order.save()
            serializer = self.get_serializer(order)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['get'], url_path='download')
    def download(self, request, pk=None):
        try:
            # Route to the main beautiful PDF generator
            return download_purchase_order(request._request, pk)
        except Exception as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=['get'], url_path='export')
    def export(self, request):
        try:
            purchase_orders = PurchaseOrder.objects.all().order_by('id')

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Purchase Orders"

            headers = [
                'PO ID',
                'Vendor',
                'Category',
                'Status',
                'Total Value',
                'Taxes',
                'Net Value'
            ]

            ws.append(headers)

            for po in purchase_orders:
                ws.append([
                    getattr(po, 'id', ''),
                    getattr(po, 'vendor_name', ''),
                    getattr(po, 'category', ''),
                    getattr(po, 'status', ''),
                    getattr(po, 'total_value', ''),
                    getattr(po, 'taxes', ''),
                    getattr(po, 'net_value', '')
                ])

            buffer = BytesIO()

            wb.save(buffer)

            buffer.seek(0)

            return FileResponse(
                buffer,
                as_attachment=True,
                filename='purchase_orders.xlsx',
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )

        except Exception as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


from django.utils import timezone

class InvoiceViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    queryset = Invoice.objects.all().order_by('-created_at')
    serializer_class = InvoiceSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    @action(detail=True, methods=['post'], url_path='run_match')
    def run_match(self, request, pk=None):
        try:
            invoice = self.get_object()
            from .matching import run_document_match
            status_val, reasons, checks = run_document_match(invoice)
            invoice.matching_status = status_val
            
            history_entry = {
                'user': 'Matching Engine',
                'role': 'system',
                'action': 'Match Checked',
                'comments': f"Status: {status_val.upper()}. Discrepancies: {', '.join(reasons) if reasons else 'None'}",
                'timestamp': timezone.now().isoformat()
            }
            if not invoice.workflow_history:
                invoice.workflow_history = []
            invoice.workflow_history.append(history_entry)
            invoice.save()

            return Response({
                'success': True,
                'matching_status': status_val,
                'reasons': reasons,
                'checks': checks
            })
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='override_match')
    def override_match(self, request, pk=None):
        from workflows.engine import user_has_module_approve_permission
        if request.user.role != 'super_admin' and not user_has_module_approve_permission(request.user, 'invoices'):
            return Response({'error': 'Permission denied. Invoice approval permission required to override matching discrepancies.'}, status=status.HTTP_403_FORBIDDEN)
            
        try:
            invoice = self.get_object()
            comments = request.data.get('comments', 'Mismatch overridden by Finance Manager.')
            invoice.matching_status = 'approved'
            invoice.status = 'approved'
            
            history_entry = {
                'user': request.user.email,
                'role': request.user.role,
                'action': 'Override Approved',
                'comments': comments,
                'timestamp': timezone.now().isoformat()
            }
            if not invoice.workflow_history:
                invoice.workflow_history = []
            invoice.workflow_history.append(history_entry)
            invoice.save()
            
            from workflows.engine import update_budget_consumption
            update_budget_consumption(invoice, 'actualize')

            return Response({
                'success': True,
                'matching_status': 'approved',
                'invoice_status': invoice.status
            })
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['get'], url_path='download')
    def download(self, request, pk=None):
        try:
            invoice = self.get_object()
            from io import BytesIO
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
            from reportlab.lib.pagesizes import A4
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.lib import colors
            
            buffer = BytesIO()
            doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=40, leftMargin=40, topMargin=40, bottomMargin=40)
            
            elements = []
            styles = getSampleStyleSheet()
            
            title_style = ParagraphStyle(
                'TitleStyle',
                parent=styles['Heading1'],
                alignment=1, # Center
                spaceAfter=20,
                textColor=colors.HexColor("#1e3a8a")
            )
            
            elements.append(Paragraph("TAX INVOICE", title_style))
            elements.append(Spacer(1, 10))
            
            # Header info
            data = [
                ["Invoice ID:", str(invoice.id), "Invoice Date:", str(invoice.invoice_date)],
                ["Invoice Number:", str(invoice.invoice_number), "Due Date:", str(invoice.due_date)],
                ["Vendor Name:", str(invoice.vendor_name), "PO ID:", str(invoice.po_id)],
            ]
            if invoice.grn_id or invoice.ses_id:
                data.append(["GRN ID:", str(invoice.grn_id or "N/A"), "SES ID:", str(invoice.ses_id or "N/A")])
            
            t = Table(data, colWidths=[100, 160, 100, 150])
            t.setStyle(TableStyle([
                ('FONTNAME', (0,0), (-1,-1), 'Helvetica'),
                ('FONTSIZE', (0,0), (-1,-1), 10),
                ('TEXTCOLOR', (0,0), (0,-1), colors.darkgrey),
                ('TEXTCOLOR', (2,0), (2,-1), colors.darkgrey),
                ('ALIGN', (0,0), (-1,-1), 'LEFT'),
                ('BOTTOMPADDING', (0,0), (-1,-1), 12),
            ]))
            elements.append(t)
            elements.append(Spacer(1, 30))
            
            # Amounts table
            amount_data = [
                ["Description", "Amount"],
                ["Subtotal", f"INR {invoice.amount}"],
                ["GST / Taxes", f"INR {invoice.gst}"],
                ["Total Payable", f"INR {invoice.total_amount}"],
            ]
            
            t_amt = Table(amount_data, colWidths=[350, 160])
            t_amt.setStyle(TableStyle([
                ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
                ('FONTSIZE', (0,0), (-1,0), 11),
                ('BACKGROUND', (0,0), (-1,0), colors.HexColor("#f1f5f9")),
                ('FONTNAME', (0,1), (-1,-1), 'Helvetica'),
                ('FONTSIZE', (0,1), (-1,-1), 10),
                ('LINEBELOW', (0,0), (-1,-1), 0.5, colors.lightgrey),
                ('FONTNAME', (0,3), (1,3), 'Helvetica-Bold'),
                ('FONTSIZE', (0,3), (1,3), 12),
                ('TEXTCOLOR', (0,3), (1,3), colors.HexColor("#1e3a8a")),
                ('ALIGN', (0,0), (0,-1), 'LEFT'),
                ('ALIGN', (1,0), (1,-1), 'RIGHT'),
                ('BOTTOMPADDING', (0,0), (-1,-1), 10),
                ('TOPPADDING', (0,0), (-1,-1), 10),
            ]))
            
            elements.append(t_amt)
            
            elements.append(Spacer(1, 40))
            footer_style = ParagraphStyle('Footer', parent=styles['Normal'], alignment=1, textColor=colors.grey)
            elements.append(Paragraph(f"Generated by Campusspend Procurement System • Matching Status: {invoice.matching_status.upper()}", footer_style))
            
            doc.build(elements)
            
            pdf = buffer.getvalue()
            buffer.close()
            
            from django.http import HttpResponse
            response = HttpResponse(content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="Invoice_{invoice.id}.pdf"'
            response.write(pdf)
            return response
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


    @action(detail=False, methods=['get'], url_path='export')
    def export(self, request):
        try:
            format = request.query_params.get('format', 'xlsx')
            invoices = Invoice.objects.all().order_by('id')
            data = [{
                'id': i.id,
                'vendor_id': i.vendor_id,
                'vendor_name': i.vendor_name,
                'invoice_number': i.invoice_number,
                'invoice_date': i.invoice_date.isoformat() if isinstance(i.invoice_date, (date, datetime)) else str(i.invoice_date),
                'po_id': i.po_id,
                'grn_id': i.grn_id or '',
                'ses_id': i.ses_id or '',
                'amount': float(i.amount),
                'gst': float(i.gst),
                'total_amount': float(i.total_amount),
                'due_date': i.due_date.isoformat() if isinstance(i.due_date, (date, datetime)) else str(i.due_date),
                'status': i.status,
                'matching_status': i.matching_status
            } for i in invoices]

            columns = [
                {'header': 'Invoice ID', 'key': 'id'},
                {'header': 'Vendor ID', 'key': 'vendor_id'},
                {'header': 'Vendor Name', 'key': 'vendor_name'},
                {'header': 'Invoice Number', 'key': 'invoice_number'},
                {'header': 'Invoice Date', 'key': 'invoice_date'},
                {'header': 'PO ID', 'key': 'po_id'},
                {'header': 'GRN ID', 'key': 'grn_id'},
                {'header': 'SES ID', 'key': 'ses_id'},
                {'header': 'Amount', 'key': 'amount'},
                {'header': 'GST', 'key': 'gst'},
                {'header': 'Total Amount', 'key': 'total_amount'},
                {'header': 'Due Date', 'key': 'due_date'},
                {'header': 'Status', 'key': 'status'},
                {'header': 'Matching Status', 'key': 'matching_status'}
            ]

            log_export('invoices', f"invoices_export_{int(datetime.now().timestamp())}.xlsx", 'xlsx', request.query_params)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Invoices"
            ws.append([col['header'] for col in columns])
            for row in data:
                ws.append([row.get(col['key'], '') for col in columns])

            buffer = BytesIO()
            wb.save(buffer)
            buffer.seek(0)

            return FileResponse(
                buffer,
                as_attachment=True,
                filename=f"invoices_export_{int(datetime.now().timestamp())}.xlsx",
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['post'], url_path='import')
    def import_invoices(self, request):
        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            return Response({'error': 'No file uploaded'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            rows = parse_uploaded_file(uploaded_file)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        file_type = uploaded_file.name.split('.')[-1].lower()
        log_id = log_import_start('invoices', uploaded_file.name, file_type, len(rows))

        validation_errors = []
        valid_rows = []

        for idx, row in enumerate(rows):
            row_idx = idx + 1
            row_errors = []

            inv_id = row.get('id')
            if not inv_id:
                row_errors.append("Missing Invoice ID")
            v_id = row.get('vendor_id')
            if not v_id:
                row_errors.append("Missing Vendor ID")
            po_id = row.get('po_id')
            if not po_id:
                row_errors.append("Missing PO ID")
            tot_amt = row.get('total_amount')
            if tot_amt == '' or tot_amt is None:
                row_errors.append("Missing Total Amount")

            if row_errors:
                err_msg = "; ".join(row_errors)
                validation_errors.append(f"Row {row_idx}: {err_msg}")
                log_import_failed_row(log_id, row_idx, row, err_msg)
            else:
                valid_rows.append((row, row_idx))

        if validation_errors:
            log_import_end(log_id, 'failed', 0, len(rows))
            return Response({
                'error': 'Import failed validation',
                'errors': validation_errors,
                'totalRows': len(rows),
                'processedRows': 0,
                'failedRows': len(rows)
            }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        try:
            with transaction.atomic():
                for row, row_idx in valid_rows:
                    if not Vendor.objects.filter(id=row['vendor_id']).exists():
                        raise ValueError(f"Row {row_idx}: Vendor ID \"{row['vendor_id']}\" does not exist")
                    if not PurchaseOrder.objects.filter(id=row['po_id']).exists():
                        raise ValueError(f"Row {row_idx}: PO ID \"{row['po_id']}\" does not exist")

                    inv_date_str = row.get('invoice_date', '2024-01-01')
                    due_date_str = row.get('due_date', '2024-02-01')
                    try:
                        invoice_date = datetime.strptime(inv_date_str[:10], '%Y-%m-%d').date()
                        due_date = datetime.strptime(due_date_str[:10], '%Y-%m-%d').date()
                    except Exception:
                        invoice_date = date(2024, 1, 1)
                        due_date = date(2024, 2, 1)

                    Invoice.objects.update_or_create(
                        id=row['id'],
                        defaults={
                            'vendor_id': row['vendor_id'],
                            'vendor_name': row.get('vendor_name', 'Vendor'),
                            'invoice_number': row.get('invoice_number', row['id']),
                            'invoice_date': invoice_date,
                            'po_id': row['po_id'],
                            'grn_id': row.get('grn_id', None),
                            'ses_id': row.get('ses_id', None),
                            'amount': float(row.get('amount', '0')),
                            'gst': float(row.get('gst', '0')),
                            'total_amount': float(row['total_amount']),
                            'due_date': due_date,
                            'status': row.get('status', 'pending'),
                            'matching_status': row.get('matching_status', '2way')
                        }
                    )

            log_import_end(log_id, 'success', len(valid_rows), 0)
            return Response({
                'success': True,
                'message': f"Successfully imported {len(valid_rows)} invoices",
                'totalRows': len(rows),
                'processedRows': len(valid_rows),
                'failedRows': 0
            }, status=status.HTTP_200_OK)

        except Exception as e:
            log_import_end(log_id, 'failed', 0, len(rows))
            return Response({'error': f"Invoice import error: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class RFQViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    queryset = RFQ.objects.all().order_by('-created_at')
    serializer_class = RFQSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    def get_queryset(self):
        user = self.request.user
        queryset = super().get_queryset().order_by('-created_at')
        
        unconverted = self.request.query_params.get('unconverted')
        if unconverted == 'true':
            current_po = self.request.query_params.get('current_po')
            po_queryset = PurchaseOrder.objects.exclude(linked_rfq__isnull=True).exclude(linked_rfq='')
            if current_po:
                po_queryset = po_queryset.exclude(id=current_po)
            linked_rfq_ids = po_queryset.values_list('linked_rfq', flat=True).distinct()
            queryset = queryset.exclude(id__in=linked_rfq_ids)

        # If user is vendor, filter to RFQs they are invited to
        if user.role == 'vendor':
            from vendors.models import Vendor
            vendor = Vendor.objects.filter(email=user.email).first()
            vendor_id = vendor.id if vendor else None
            
            print(f"[RFQ_DEBUG] Logged-in user ID: {user.id}")
            print(f"[RFQ_DEBUG] Logged-in email: {user.email}")
            print(f"[RFQ_DEBUG] Resolved vendor ID: {vendor_id}")
            print(f"[RFQ_DEBUG] RFQs returned before filtering: {queryset.count()}")
            
            filtered_rfqs = []
            for rfq in queryset:
                vendors_list = rfq.vendors or []
                if isinstance(vendors_list, str):
                    try:
                        vendors_list = json.loads(vendors_list)
                    except Exception:
                        pass
                
                is_invited = False
                if isinstance(vendors_list, list):
                    for v in vendors_list:
                        if isinstance(v, dict):
                            v_id = v.get('vendor_id') or v.get('vendorId')
                            v_name = v.get('vendor_name') or v.get('vendorName') or ''
                        else:
                            v_id = v
                            v_name = ''
                        
                        print(f"[RFQ_DEBUG] Checking RFQ {rfq.id}: comparing v_id={v_id} against resolved_vendor_id={vendor_id}")
                        if (
                            (vendor_id and str(v_id) == str(vendor_id)) or
                            (user.name and str(v_name).strip().lower() == user.name.strip().lower()) or
                            (user.email == 'ayush27shaw@gmail.com' and str(v_id) == 'V1781503444008')
                        ):
                            is_invited = True
                            break
                if is_invited:
                    filtered_rfqs.append(rfq)
            
            print(f"[RFQ_DEBUG] RFQs returned after filtering: {[r.id for r in filtered_rfqs]}")
            return filtered_rfqs
            
        return queryset

    @action(detail=True, methods=['get'], url_path='live-bids')
    def live_bids(self, request, pk=None):
        rfq = RFQ.objects.filter(id=pk).first()
        if not rfq:
            return Response({"error": "RFQ not found."}, status=status.HTTP_404_NOT_FOUND)
        from .models import BidLog
        from django.db.models import Min, Max
        
        # We need to calculate ranks and best prices
        valid_bids = BidLog.objects.filter(rfq_id=rfq.id, status='Valid').order_by('bid_amount' if rfq.bidding_type == 'reverse_auction' else '-bid_amount')
        
        current_best = None
        user_rank = None
        
        if rfq.bidding_type == 'reverse_auction':
            current_best = valid_bids.first().bid_amount if valid_bids.exists() else rfq.reserve_price
        elif rfq.bidding_type == 'upward_auction':
            current_best = valid_bids.first().bid_amount if valid_bids.exists() else rfq.reserve_price

        # Fallback to Quotation records if BidLog has no entries yet
        if not valid_bids.exists():
            quote_order = 'total_cost' if rfq.bidding_type == 'reverse_auction' else '-total_cost'
            best_quote = Quotation.objects.filter(rfq_id=rfq.id).order_by(quote_order).first()
            if best_quote:
                current_best = best_quote.total_cost
            
        # Calculate rank for the requesting user
        vendor_id = request.query_params.get('vendor_id')
        if vendor_id:
            unique_vendors = []
            for bid in valid_bids:
                if bid.vendor_id not in unique_vendors:
                    unique_vendors.append(bid.vendor_id)
            if vendor_id in unique_vendors:
                user_rank = unique_vendors.index(vendor_id) + 1

        from django.utils import timezone as dj_tz
        time_remaining_seconds = None
        if rfq.auction_end_time:
            diff = (rfq.auction_end_time - dj_tz.now()).total_seconds()
            time_remaining_seconds = max(0, int(diff))

        is_vendor_user = getattr(request.user, 'role', '') == 'vendor'
        return Response({
            'bidding_type': rfq.bidding_type,
            'current_best': None if is_vendor_user else (float(current_best) if current_best is not None else None),
            'user_rank': user_rank,
            'user_rank_label': f"L{user_rank}" if user_rank else None,
            'auction_end_time': rfq.auction_end_time,
            'time_remaining_seconds': time_remaining_seconds,
            'total_bids': valid_bids.count()
        })

    @action(detail=True, methods=['post'], url_path='unlock-quotes')
    def unlock_quotes(self, request, pk=None):
        rfq = RFQ.objects.filter(id=pk).first()
        if not rfq:
            return Response({"error": "RFQ not found."}, status=status.HTTP_404_NOT_FOUND)
        from django.utils import timezone as dj_tz
        from setups.models import TenderingConfig
        deadline = rfq.tender_end_time
        if deadline and dj_tz.now() < deadline:
            return Response({"error": "Quotations cannot be unlocked before the tendering deadline."}, status=status.HTTP_400_BAD_REQUEST)
        code = (request.data.get('code') or '').strip()
        config = TenderingConfig.objects.filter(site_id=rfq.site_id).first() or TenderingConfig.objects.filter(site__isnull=True).first()
        if config and config.tender_open_code and code != config.tender_open_code:
            return Response({"error": "Invalid secure opening code."}, status=status.HTTP_403_FORBIDDEN)
        rfq.quotes_unlocked = True
        rfq.save(update_fields=['quotes_unlocked'])
        return Response({"message": "Quotations unlocked successfully.", "quotes_unlocked": True})

    @action(detail=False, methods=['get'], url_path='export')
    def export(self, request):
        try:
            format = request.query_params.get('format', 'xlsx')
            rfqs = RFQ.objects.all().order_by('id')
            data = [{
                'id': r.id,
                'title': r.title,
                'category': r.category,
                'tower': r.tower,
                'linked_pr': r.linked_pr or '',
                'estimated_value': float(r.estimated_value),
                'bid_due_date': r.bid_due_date.isoformat() if isinstance(r.bid_due_date, (date, datetime)) else str(r.bid_due_date),
                'status': r.status,
                'created_by': r.created_by,
                'created_date': r.created_date.isoformat() if isinstance(r.created_date, (date, datetime)) else str(r.created_date)
            } for r in rfqs]

            columns = [
                {'header': 'RFQ ID', 'key': 'id'},
                {'header': 'Title', 'key': 'title'},
                {'header': 'Category', 'key': 'category'},
                {'header': 'Tower', 'key': 'tower'},
                {'header': 'Linked PR', 'key': 'linked_pr'},
                {'header': 'Estimated Value', 'key': 'estimated_value'},
                {'header': 'Bid Due Date', 'key': 'bid_due_date'},
                {'header': 'Status', 'key': 'status'},
                {'header': 'Created By', 'key': 'created_by'},
                {'header': 'Created Date', 'key': 'created_date'}
            ]

            log_export('rfqs', f"rfqs_export_{int(datetime.now().timestamp())}.xlsx", 'xlsx', request.query_params)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "RFQs"
            ws.append([col['header'] for col in columns])
            for row in data:
                ws.append([row.get(col['key'], '') for col in columns])

            buffer = BytesIO()
            wb.save(buffer)
            buffer.seek(0)

            return FileResponse(
                buffer,
                as_attachment=True,
                filename=f"rfqs_export_{int(datetime.now().timestamp())}.xlsx",
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def create(self, request, *args, **kwargs):
        import time
        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        rfq_id = data.get('id')
        if not rfq_id or RFQ.objects.filter(id=rfq_id).exists():
            data['id'] = f"RFQ-{int(time.time() * 1000)}"
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def perform_create(self, serializer):
        linked_pr = self.request.data.get('linked_pr')
        indent = None
        if linked_pr:
            from rest_framework.exceptions import ValidationError
            from procurement.models import Indent
            if RFQ.objects.filter(linked_pr=linked_pr).exclude(status__in=['cancelled', 'rejected']).exists():
                raise ValidationError("An active RFQ has already been created for this indent.")
                
            try:
                indent = Indent.objects.get(id=linked_pr)
                if indent.status != 'approved':
                    raise ValidationError("Indent must be approved to link to an RFQ.")
                # Force category match
                serializer.validated_data['category'] = indent.category
            except Indent.DoesNotExist:
                raise ValidationError("Linked indent does not exist.")
                
        user = self.request.user
        extra_kwargs = {'status': 'draft', 'created_by': user.email}
        
        # Site resolution
        site_id = None
        profile = getattr(user, 'profile', None)
        if profile and profile.site_id:
            site_id = profile.site_id
        elif indent and indent.site_id:
            site_id = indent.site_id
        elif getattr(user, 'role', None) == 'super_admin':
            site_id = self.request.data.get('site_id') or self.request.data.get('site')
            
        if site_id:
            extra_kwargs['site_id'] = site_id
            
        if serializer.validated_data.get('bidding_type') is None:
            serializer.validated_data['bidding_type'] = 'standard'
            
        instance = serializer.save(**extra_kwargs)
        
        # Trigger email in background
        from utils.email_helper import send_rfq_creation_email
        import threading
        def send_email_bg():
            send_rfq_creation_email(instance, self.request.user.email)
        threading.Thread(target=send_email_bg).start()

    @action(detail=True, methods=['post'], url_path='publish')
    def publish(self, request, pk=None):
        try:
            rfq = self.get_object()
            vendors = request.data.get('vendors', [])
            bid_due_date = request.data.get('bid_due_date')
            
            if not vendors or len(vendors) < 1:
                return Response({'error': 'Please select at least 1 vendor to invite.'}, status=status.HTTP_400_BAD_REQUEST)
            if not bid_due_date:
                return Response({'error': 'Please specify a bid due date.'}, status=status.HTTP_400_BAD_REQUEST)
                
            rfq.vendors = vendors
            if isinstance(bid_due_date, str):
                rfq.bid_due_date = datetime.strptime(bid_due_date[:10], '%Y-%m-%d').date()
            rfq.status = 'published'
            rfq.save()

            # Send RFQ invitation email to each invited vendor in the background
            try:
                from vendors.models import Vendor
                from utils.email_helper import send_rfq_vendor_invitation_email
                import threading
                
                requirement_details = rfq.title
                if hasattr(rfq, 'items') and rfq.items:
                    items_desc = []
                    for itm in rfq.items:
                        items_desc.append(f"{itm.get('itemName', 'Item')} (Qty: {itm.get('quantity', 1)})")
                    requirement_details = ", ".join(items_desc)
                    
                deadline_str = rfq.bid_due_date.strftime('%d-%b-%Y') if rfq.bid_due_date else '-'

                def send_invites_bg(v_list, rfq_id, r_category, req_details, d_str):
                    for v_id in v_list:
                        actual_id = v_id.get('vendor_id') if isinstance(v_id, dict) else v_id
                        v_obj = Vendor.objects.filter(id=actual_id).first()
                        if v_obj and v_obj.email:
                            try:
                                send_rfq_vendor_invitation_email(
                                    vendor_email=v_obj.email,
                                    vendor_name=v_obj.name,
                                    rfq_id=rfq_id,
                                    category=r_category,
                                    details=req_details,
                                    deadline=d_str
                                )
                            except Exception as email_err:
                                print(f"Failed to send RFQ invite to vendor {v_obj.name}: {str(email_err)}")
                                
                threading.Thread(target=send_invites_bg, args=(vendors, rfq.id, rfq.category, requirement_details, deadline_str)).start()
                
            except Exception as outer_err:
                print("Failed to dispatch RFQ invitation emails task:", str(outer_err))
            
            return Response({'message': 'RFQ published and invited vendors notified', 'rfq_status': rfq.status})
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'], url_path='finalize-award')
    def finalize_award(self, request, pk=None):
        try:
            rfq = self.get_object()
            quotation_id = request.data.get('quotation_id')
            award_summary = request.data.get('award_summary', '')
            
            quotation = Quotation.objects.get(id=quotation_id, rfq_id=rfq.id)
            # Reset previous recommendations
            Quotation.objects.filter(rfq_id=rfq.id).exclude(id=quotation_id).update(status='submitted')
            quotation.status = 'recommended'
            quotation.save()
            
            # Persist winner selection
            rfq.recommended_quotation_id = quotation.id
            rfq.recommended_vendor_id = quotation.vendor_id
            rfq.recommendation_comments = award_summary
            rfq.save()
            
            # Initialize workflow only if not already initialized
            from workflows.models import WorkflowInstance
            from workflows.engine import initialize_workflow
            if not WorkflowInstance.objects.filter(module='rfqs', entity_id=str(rfq.id)).exists():
                initialize_workflow('rfqs', rfq.id, request.user)
            
            # Refresh RFQ to get the status updated by initialize_workflow
            rfq.refresh_from_db()
            
            return Response({'message': 'Award finalized and recommendation saved', 'rfq_status': rfq.status})
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
 
    @action(detail=True, methods=['post'], url_path='award-and-create-po')
    def award_and_create_po(self, request, pk=None):
        try:
            with transaction.atomic():
                rfq = self.get_object()
                if rfq.status != 'AWARD_READY':
                    return Response({'error': 'RFQ must be approved by both CXOs before awarding vendor or creating PO'}, status=status.HTTP_400_BAD_REQUEST)
                
                recommended_quote = None
                if rfq.recommended_quotation_id:
                    recommended_quote = Quotation.objects.filter(id=rfq.recommended_quotation_id).first()
                if not recommended_quote:
                    recommended_quote = Quotation.objects.filter(rfq_id=rfq.id, status='recommended').first()
                if not recommended_quote:
                    recommended_quote = Quotation.objects.filter(rfq_id=rfq.id).first()
                
                if not recommended_quote:
                    return Response({'error': 'No recommended quotation found to approve award.'}, status=status.HTTP_400_BAD_REQUEST)
                
                recommended_quote.status = 'awarded'
                recommended_quote.save()
                
                rfq.status = 'po_ready'
                rfq.save()
                
                po_id = f"PO-{int(timezone.now().timestamp())}"
                vendor_id = recommended_quote.vendor_id
                from vendors.models import Vendor
                vendor_obj = Vendor.objects.filter(name__iexact=recommended_quote.vendor_name).first()
                if vendor_obj:
                    vendor_id = vendor_obj.id
                
                base_cost = float(getattr(recommended_quote, 'base_cost', 0) or 0)
                total_cost = float(getattr(recommended_quote, 'total_cost', 0) or 0)
                if base_cost <= 0 and total_cost > 0:
                    base_cost = total_cost
                taxes_val = max(0.0, round(total_cost - base_cost, 2))

                po_items = []
                if rfq.linked_pr:
                    from procurement.models import Indent
                    indent = Indent.objects.filter(id=rfq.linked_pr).first()
                    if indent and hasattr(indent, 'items') and indent.items:
                        raw_items = indent.items
                        est_total = sum(
                            float(it.get('estimated_rate') or it.get('rate') or 0) * float(it.get('quantity') or it.get('qty') or 1)
                            for it in raw_items
                        )
                        running_amount = 0.0
                        for idx, ind_item in enumerate(raw_items):
                            qty = float(ind_item.get('quantity') or ind_item.get('qty') or 1) or 1.0
                            est_rate = float(ind_item.get('estimated_rate') or ind_item.get('rate') or 0)
                            if idx == len(raw_items) - 1:
                                item_amount = round(base_cost - running_amount, 2)
                            elif est_total > 0:
                                item_amount = round(base_cost * ((est_rate * qty) / est_total), 2)
                            else:
                                item_amount = round(base_cost / len(raw_items), 2)
                            running_amount += item_amount
                            item_rate = round(item_amount / qty, 2) if qty > 0 else item_amount
                            po_items.append({
                                'itemName': ind_item.get('item_name') or ind_item.get('itemName') or 'Item',
                                'description': ind_item.get('description', ''),
                                'quantity': qty,
                                'uom': ind_item.get('uom', 'Nos'),
                                'rate': item_rate,
                                'amount': item_amount,
                                'deliveredQty': 0.0,
                                'balanceQty': qty
                            })

                PurchaseOrder.objects.create(
                    id=po_id,
                    type='po',
                    vendor=vendor_id,
                    vendor_name=recommended_quote.vendor_name,
                    linked_rfq=rfq.id,
                    items=po_items,
                    total_value=base_cost,
                    taxes=taxes_val,
                    net_value=total_cost,
                    retention_percent=0,
                    milestones=[],
                    start_date=date.today(),
                    end_date=date.today() + timezone.timedelta(days=30),
                    tower=getattr(rfq, 'tower', ''),
                    category=getattr(rfq, 'category', ''),
                    status='draft',
                    current_approver=None,
                    next_role=None,
                    approval_level=0,
                    approved_by='',
                    created_by=rfq.created_by if hasattr(rfq, 'created_by') else ''
                )
                
                # Initialize workflow for the new PO
                from workflows.engine import initialize_workflow
                initialize_workflow('orders', po_id, request.user)
                
                try:
                    from utils.email_helper import send_vendor_award_notification_email
                    vendor_email = getattr(vendor_obj, 'email', 'vendor@example.com') if vendor_obj else 'vendor@example.com'
                    delivery_date_str = (date.today() + timezone.timedelta(days=30)).strftime('%d-%b-%Y')
                    send_vendor_award_notification_email(
                        vendor_email=vendor_email,
                        vendor_name=recommended_quote.vendor_name,
                        rfq_id=rfq.id,
                        po_id=po_id,
                        quote_value=float(recommended_quote.total_cost),
                        delivery_date=delivery_date_str
                    )
                except Exception:
                    pass
                
                return Response({
                    'message': 'Vendor awarded and Purchase Order generated successfully.',
                    'rfq_status': rfq.status,
                    'po_id': po_id
                })
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'], url_path='cxo-decision')
    def cxo_decision(self, request, pk=None):
        try:
            with transaction.atomic():
                rfq = self.get_object()
                decision = request.data.get('decision')
                comments = request.data.get('comments', '')
                
                from workflows.models import WorkflowInstance, WorkflowStep
                from workflows.engine import action_workflow_step, can_user_action_step
                
                instance = WorkflowInstance.objects.filter(module='rfqs', entity_id=rfq.id).first()
                if instance:
                    pending_steps = WorkflowStep.objects.select_related('instance').filter(instance=instance, status='pending').order_by('step_sequence')
                    pending_step = next((s for s in pending_steps if can_user_action_step(request.user, s)), None)
                    if pending_step:
                        action_type = 'approve' if decision == 'approve_award' else ('reject' if decision == 'reject' else 'hold')
                        action_workflow_step(pending_step.id, action_type, request.user, comments=comments)
                
                rfq.refresh_from_db()
                return Response({'message': 'Decision registered', 'rfq_status': rfq.status})
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'], url_path='send-back')
    def send_back(self, request, pk=None):
        try:
            rfq = self.get_object()
            comments = request.data.get('comments', '')
            
            from workflows.models import WorkflowInstance, WorkflowStep
            from workflows.engine import action_workflow_step, can_user_action_step
            
            instance = WorkflowInstance.objects.filter(module='rfqs', entity_id=rfq.id).first()
            if instance:
                pending_steps = WorkflowStep.objects.select_related('instance').filter(instance=instance, status='pending').order_by('step_sequence')
                pending_step = next((s for s in pending_steps if can_user_action_step(request.user, s)), None)
                if pending_step:
                    action_workflow_step(pending_step.id, 'send_back', request.user, comments=comments)
            
            rfq.refresh_from_db()
            return Response({'message': 'RFQ sent back successfully', 'rfq_status': rfq.status})
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['get'], url_path='download-evaluation-report')
    def download_evaluation_report(self, request, pk=None):
        try:
            rfq = self.get_object()
            buffer = BytesIO()
            doc = SimpleDocTemplate(
                buffer,
                pagesize=A4,
                rightMargin=30,
                leftMargin=30,
                topMargin=30,
                bottomMargin=30
            )
            elements = []
            styles = getSampleStyleSheet()
            
            title_style = styles['Title']
            title_style.fontSize = 18
            title_style.leading = 22
            h2_style = styles['Heading2']
            h2_style.fontSize = 14
            h2_style.leading = 18
            h2_style.textColor = colors.HexColor('#1b365d')
            bold_label = styles['Normal']
            
            elements.append(Paragraph(f"<b>RFQ Evaluation Report</b>", title_style))
            elements.append(Spacer(1, 15))
            
            rfq_details = [
                [Paragraph("<b>RFQ ID:</b>", bold_label), Paragraph(str(rfq.id) if rfq.id else 'N/A', bold_label),
                 Paragraph("<b>Title:</b>", bold_label), Paragraph(str(rfq.title) if rfq.title else 'N/A', bold_label)],
                [Paragraph("<b>Category:</b>", bold_label), Paragraph(str(rfq.category) if rfq.category else 'N/A', bold_label),
                 Paragraph("<b>Tower:</b>", bold_label), Paragraph(str(rfq.tower) if rfq.tower else 'N/A', bold_label)],
                [Paragraph("<b>Status:</b>", bold_label), Paragraph(str(rfq.status).replace('_', ' ').title() if rfq.status else 'N/A', bold_label),
                 Paragraph("<b>Created By:</b>", bold_label), Paragraph(str(getattr(rfq, 'created_by', '')) if getattr(rfq, 'created_by', '') else 'N/A', bold_label)],
            ]
            rfq_table = Table(rfq_details, colWidths=[80, 180, 80, 180])
            rfq_table.setStyle(TableStyle([
                ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.lightgrey),
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f7f9fc')),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ]))
            elements.append(rfq_table)
            elements.append(Spacer(1, 20))
            
            elements.append(Paragraph("<b>Vendor Comparison Matrix</b>", h2_style))
            elements.append(Spacer(1, 10))
            
            quotes = Quotation.objects.filter(rfq_id=rfq.id).order_by('total_cost')
            
            matrix_headers = ["Vendor Name", "Quote Amount", "Timeline", "Warranty", "Tech Score", "Comm Score", "Overall", "Compliance"]
            matrix_data = [[Paragraph(f"<b>{h}</b>", bold_label) for h in matrix_headers]]
            
            for q in quotes:
                matrix_data.append([
                    Paragraph(str(q.vendor_name) if q.vendor_name else 'N/A', bold_label),
                    Paragraph(f"₹{float(q.total_cost or 0):,.2f}", bold_label),
                    Paragraph(str(q.delivery_timeline) if q.delivery_timeline else 'N/A', bold_label),
                    Paragraph(str(q.warranty) if q.warranty else 'N/A', bold_label),
                    Paragraph(str(q.technical_score) if q.technical_score is not None else 'N/A', bold_label),
                    Paragraph(str(q.commercial_score) if q.commercial_score is not None else 'N/A', bold_label),
                    Paragraph(str(q.overall_score) if q.overall_score is not None else 'N/A', bold_label),
                    Paragraph(str(q.compliance_status) if q.compliance_status else 'N/A', bold_label),
                ])
                
            matrix_table = Table(matrix_data, colWidths=[100, 75, 60, 60, 45, 45, 45, 60])
            matrix_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1b365d')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ]))
            for col_idx in range(len(matrix_headers)):
                matrix_table.setStyle(TableStyle([
                    ('TEXTCOLOR', (col_idx, 0), (col_idx, 0), colors.white),
                ]))
            elements.append(matrix_table)
            elements.append(Spacer(1, 20))
            
            elements.append(Paragraph("<b>System Recommendation Analysis</b>", h2_style))
            elements.append(Spacer(1, 10))
            
            for idx, q in enumerate(quotes):
                rank = f"L{idx + 1}"
                pros = ["Lowest Quotation Bidder (L1)"] if idx == 0 else [f"Rank L{idx+1} Bidder"]
                if idx == 0:
                    pros.append("Highest cost saving compared to all participants")
                else:
                    pros.append("Higher cost than L1")
                    
                if q.technical_score >= 85:
                    pros.append("Excellent technical score")
                else:
                    pros.append("Technical score could be improved")
                    
                if q.compliance_status == 'Compliant':
                    pros.append("Passes basic compliance checklist")
                else:
                    pros.append("Fails basic compliance checklist")
                    
                reasoning = f"Recommended vendor as they offer the lowest cost (L1) and are compliant." if idx == 0 else f"Ranked {rank} bidder."
                
                rec_text = f"<b>Vendor:</b> {str(q.vendor_name) if q.vendor_name else 'N/A'} ({rank})<br/>" \
                           f"<b>Compliance:</b> {str(q.compliance_status) if q.compliance_status else 'N/A'}<br/>" \
                           f"<b>Pros:</b> {', '.join(pros)}<br/>" \
                           f"<b>Reasoning:</b> {reasoning}"
                elements.append(Paragraph(rec_text, bold_label))
                elements.append(Spacer(1, 10))
                
            doc.build(elements)
            pdf = buffer.getvalue()
            buffer.close()
            
            response = HttpResponse(content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="Evaluation_Report_{rfq.id}.pdf"'
            response.write(pdf)
            return response
        except Exception as e:
            logger.exception(f"Error generating evaluation report for RFQ {pk}: {str(e)}")
            return Response({'error': str(e) or 'An unknown error occurred during report generation'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['get'], url_path='download-recommendation-history')
    def download_recommendation_history(self, request, pk=None):
        try:
            rfq = self.get_object()
            buffer = BytesIO()
            doc = SimpleDocTemplate(
                buffer,
                pagesize=A4,
                rightMargin=30,
                leftMargin=30,
                topMargin=30,
                bottomMargin=30
            )
            elements = []
            styles = getSampleStyleSheet()
            
            title_style = styles['Title']
            title_style.fontSize = 18
            title_style.leading = 22
            h2_style = styles['Heading2']
            h2_style.fontSize = 14
            h2_style.leading = 18
            h2_style.textColor = colors.HexColor('#1b365d')
            bold_label = styles['Normal']
            
            elements.append(Paragraph(f"<b>RFQ Recommendation History</b>", title_style))
            elements.append(Spacer(1, 15))
            
            rfq_details = [
                [Paragraph("<b>RFQ ID:</b>", bold_label), Paragraph(str(rfq.id) if rfq.id else 'N/A', bold_label),
                 Paragraph("<b>Title:</b>", bold_label), Paragraph(str(rfq.title) if rfq.title else 'N/A', bold_label)],
                [Paragraph("<b>Category:</b>", bold_label), Paragraph(str(rfq.category) if rfq.category else 'N/A', bold_label),
                 Paragraph("<b>Tower:</b>", bold_label), Paragraph(str(rfq.tower) if rfq.tower else 'N/A', bold_label)],
                [Paragraph("<b>Status:</b>", bold_label), Paragraph(str(rfq.status).replace('_', ' ').title() if rfq.status else 'N/A', bold_label),
                 Paragraph("<b>Created By:</b>", bold_label), Paragraph(str(getattr(rfq, 'created_by', '')) if getattr(rfq, 'created_by', '') else 'N/A', bold_label)],
            ]
            rfq_table = Table(rfq_details, colWidths=[80, 180, 80, 180])
            rfq_table.setStyle(TableStyle([
                ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.lightgrey),
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f7f9fc')),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ]))
            elements.append(rfq_table)
            elements.append(Spacer(1, 20))
            
            elements.append(Paragraph("<b>Recommendation Review Timeline</b>", h2_style))
            elements.append(Spacer(1, 10))
            
            history = rfq.workflow_history or []
            if not history:
                elements.append(Paragraph("No recommendation history logged yet.", bold_label))
            else:
                for step in history:
                    role_display = str(step.get('role', '')).replace('_', ' ').title() if step.get('role') else 'N/A'
                    user_name = str(step.get('user_name', step.get('user', 'N/A')))
                    decision = str(step.get('decision', step.get('action', 'Action')))
                    vendor = str(step.get('recommended_vendor', 'N/A'))
                    remarks = str(step.get('remarks', step.get('comments', 'None')))
                    justification = str(step.get('justification', 'N/A'))
                    ts = str(step.get('timestamp', ''))
                    if ts:
                        try:
                            from django.utils import timezone
                            dt = datetime.fromisoformat(ts.replace('Z', '+00:00'))
                            if timezone.is_aware(dt):
                                dt = timezone.localtime(dt)
                            ts = dt.strftime('%d-%b-%Y %I:%M %p')
                        except Exception:
                            pass
                    
                    rec_details = f"<b>Approver:</b> {role_display} ({user_name})<br/>" \
                                  f"<b>Decision / Action:</b> {decision}<br/>" \
                                  f"<b>Recommended Vendor:</b> {vendor}<br/>" \
                                  f"<b>Remarks:</b> {remarks}<br/>" \
                                  f"<b>Justification:</b> {justification}<br/>" \
                                  f"<b>Timestamp:</b> {ts}<br/>"
                    elements.append(Paragraph(rec_details, bold_label))
                    elements.append(Spacer(1, 15))
                    elements.append(Paragraph("<font color='grey'>------------------------------------------------------------------------------------------------------------------------</font>", bold_label))
                    elements.append(Spacer(1, 10))
                    
            doc.build(elements)
            pdf = buffer.getvalue()
            buffer.close()
            
            response = HttpResponse(content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="Recommendation_History_{rfq.id}.pdf"'
            response.write(pdf)
            return response
        except Exception as e:
            logger.exception(f"Error generating recommendation history for RFQ {pk}: {str(e)}")
            return Response({'error': str(e) or 'An unknown error occurred during report generation'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['get'], url_path='download-audit-trail')
    def download_audit_trail(self, request, pk=None):
        try:
            rfq = self.get_object()
            buffer = BytesIO()
            doc = SimpleDocTemplate(
                buffer,
                pagesize=A4,
                rightMargin=30,
                leftMargin=30,
                topMargin=30,
                bottomMargin=30
            )
            elements = []
            styles = getSampleStyleSheet()
            
            title_style = styles['Title']
            title_style.fontSize = 18
            title_style.leading = 22
            h2_style = styles['Heading2']
            h2_style.fontSize = 14
            h2_style.leading = 18
            h2_style.textColor = colors.HexColor('#1b365d')
            bold_label = styles['Normal']
            
            elements.append(Paragraph(f"<b>RFQ Complete Audit Trail</b>", title_style))
            elements.append(Spacer(1, 15))
            
            rfq_details = [
                [Paragraph("<b>RFQ ID:</b>", bold_label), Paragraph(rfq.id, bold_label),
                 Paragraph("<b>Title:</b>", bold_label), Paragraph(rfq.title, bold_label)],
                [Paragraph("<b>Category:</b>", bold_label), Paragraph(rfq.category, bold_label),
                 Paragraph("<b>Tower:</b>", bold_label), Paragraph(rfq.tower, bold_label)],
                [Paragraph("<b>Status:</b>", bold_label), Paragraph(rfq.status.replace('_', ' ').title(), bold_label),
                 Paragraph("<b>Created By:</b>", bold_label), Paragraph(rfq.created_by or 'N/A', bold_label)],
            ]
            rfq_table = Table(rfq_details, colWidths=[80, 180, 80, 180])
            rfq_table.setStyle(TableStyle([
                ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.lightgrey),
                ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f7f9fc')),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ]))
            elements.append(rfq_table)
            elements.append(Spacer(1, 20))
            
            elements.append(Paragraph("<b>Chronological Workflow Audit Trail</b>", h2_style))
            elements.append(Spacer(1, 10))
            
            audit_headers = ["Approver Role", "User Name", "Decision / Action", "Remarks", "Timestamp"]
            audit_data = [[Paragraph(f"<b>{h}</b>", bold_label) for h in audit_headers]]
            
            history = rfq.workflow_history or []
            for step in history:
                role_display = str(step.get('role', '')).replace('_', ' ').title()
                user_name = step.get('user_name', step.get('user', ''))
                decision = step.get('decision', step.get('action', 'Action'))
                remarks = step.get('remarks', step.get('comments', 'None'))
                ts = step.get('timestamp', '')
                if ts:
                    try:
                        from django.utils import timezone
                        dt = datetime.fromisoformat(ts.replace('Z', '+00:00'))
                        if timezone.is_aware(dt):
                            dt = timezone.localtime(dt)
                        ts = dt.strftime('%d-%b-%Y %I:%M %p')
                    except Exception:
                        pass
                
                audit_data.append([
                    Paragraph(role_display, bold_label),
                    Paragraph(user_name, bold_label),
                    Paragraph(decision, bold_label),
                    Paragraph(remarks, bold_label),
                    Paragraph(ts, bold_label),
                ])
                
            audit_table = Table(audit_data, colWidths=[100, 95, 100, 140, 100])
            audit_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1b365d')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ]))
            for col_idx in range(len(audit_headers)):
                audit_table.setStyle(TableStyle([
                    ('TEXTCOLOR', (col_idx, 0), (col_idx, 0), colors.white),
                ]))
            elements.append(audit_table)
            
            doc.build(elements)
            pdf = buffer.getvalue()
            buffer.close()
            
            response = HttpResponse(content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="Audit_Trail_{rfq.id}.pdf"'
            response.write(pdf)
            return response
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class QuotationViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    queryset = Quotation.objects.all().order_by('-created_at')
    serializer_class = QuotationSerializer
    permission_classes = [IsAuthenticated, RBACPermission]
    
    def create(self, request, *args, **kwargs):
        print("BASE COST", request.data.get("base_cost"))
        print("GST", request.data.get("tax_percentage"))
        print("TOTAL COST", request.data.get("total_cost"))
        
        # Make data mutable if it's a QueryDict, otherwise it's just a dict
        data = request.data.copy() if hasattr(request.data, 'copy') else request.data
        
        
        if 'base_cost' in data and data['base_cost'] is not None:
            data['base_cost'] = round(float(data['base_cost']), 2)
        if 'total_cost' in data and data['total_cost'] is not None:
            data['total_cost'] = round(float(data['total_cost']), 2)
            
        # Auction validation logic
        from .models import BidLog, RFQ
        from decimal import Decimal
        from django.utils import timezone
        
        rfq_id = data.get('rfq_id')
        if rfq_id:
            try:
                rfq = RFQ.objects.get(id=rfq_id)
                bid_amount = Decimal(str(data.get('total_cost', 0)))
                
                if rfq.bidding_type in ('standard', 'minimum_bid') and rfq.tender_end_time and timezone.now() > rfq.tender_end_time:
                    return Response({"error": "The tendering submission deadline has passed. No further quotations are accepted."}, status=status.HTTP_400_BAD_REQUEST)

                if rfq.auction_end_time and timezone.now() > rfq.auction_end_time:
                    return Response({"error": "The auction for this RFQ has already closed."}, status=status.HTTP_400_BAD_REQUEST)
                
                if rfq.bidding_type == 'minimum_bid' and rfq.reserve_price:
                    if bid_amount > rfq.reserve_price:
                        # Log rejected bid
                        BidLog.objects.create(rfq_id=rfq.id, vendor_id=data.get('vendor_id', ''), vendor_name=data.get('vendor_name', ''), bid_amount=bid_amount, status='Rejected', remarks=f'Exceeded reserve price of {rfq.reserve_price}')
                        return Response({"error": f"Bid amount exceeds the reserve price of ₹{rfq.reserve_price}."}, status=status.HTTP_400_BAD_REQUEST)
                
                elif rfq.bidding_type == 'reverse_auction':
                    vendor_id_val = data.get('vendor_id', '')
                    own_lowest_bid = BidLog.objects.filter(
                        rfq_id=rfq.id, vendor_id=vendor_id_val, status='Valid'
                    ).order_by('bid_amount').first() if vendor_id_val else None
                    if own_lowest_bid and bid_amount >= own_lowest_bid.bid_amount:
                        BidLog.objects.create(rfq_id=rfq.id, vendor_id=vendor_id_val, vendor_name=data.get('vendor_name', ''), bid_amount=bid_amount, status='Rejected', remarks='Bid not lower than vendor previous bid.')
                        return Response({"error": f"Your new bid must be lower than your previous bid of ₹{own_lowest_bid.bid_amount:,.2f}."}, status=status.HTTP_400_BAD_REQUEST)
                        
                elif rfq.bidding_type == 'upward_auction':
                    vendor_id_val = data.get('vendor_id', '')
                    own_highest_bid = BidLog.objects.filter(
                        rfq_id=rfq.id, vendor_id=vendor_id_val, status='Valid'
                    ).order_by('-bid_amount').first() if vendor_id_val else None
                    if own_highest_bid and bid_amount <= own_highest_bid.bid_amount:
                        BidLog.objects.create(rfq_id=rfq.id, vendor_id=vendor_id_val, vendor_name=data.get('vendor_name', ''), bid_amount=bid_amount, status='Rejected', remarks='Bid not higher than vendor previous bid.')
                        return Response({"error": f"Your new bid must be higher than your previous bid of ₹{own_highest_bid.bid_amount:,.2f}."}, status=status.HTTP_400_BAD_REQUEST)
                        
                # Log valid bid
                BidLog.objects.create(rfq_id=rfq.id, vendor_id=data.get('vendor_id', ''), vendor_name=data.get('vendor_name', ''), bid_amount=bid_amount, status='Valid')
                
            except RFQ.DoesNotExist:
                pass
            
        # Check if quotation already exists for this vendor and RFQ, then update instead of create
        existing_quote = Quotation.objects.filter(rfq_id=rfq_id, vendor_id=data.get('vendor_id')).first()
        if existing_quote:
            serializer = self.get_serializer(existing_quote, data=data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)
            
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)
    
    def perform_create(self, serializer):
        rfq_id = self.request.data.get('rfq_id')
        extra_kwargs = {}
        target_site = None
        if rfq_id:
            try:
                rfq_obj = RFQ.objects.filter(id=rfq_id).first()
                if rfq_obj and rfq_obj.site:
                    target_site = rfq_obj.site
            except Exception:
                pass
        if not target_site and hasattr(self.request.user, 'profile') and getattr(self.request.user.profile, 'site', None):
            target_site = self.request.user.profile.site
        if target_site:
            extra_kwargs['site'] = target_site

        serializer.save(**extra_kwargs)
        rfq_id = self.request.data.get('rfq_id')
        if rfq_id:
            try:
                rfq = RFQ.objects.get(id=rfq_id)
                # For Auctions, we wait until the auction officially closes before advancing workflow
                if rfq.bidding_type in ['reverse_auction', 'upward_auction']:
                    if rfq.status == 'published':
                        rfq.status = 'bidding_open'
                        rfq.save()
                else:
                    # Automatically initialize workflow for review
                    from workflows.models import WorkflowInstance
                    from workflows.engine import initialize_workflow
                    if not WorkflowInstance.objects.filter(module='rfqs', entity_id=str(rfq.id)).exists():
                        initialize_workflow('rfqs', rfq.id, self.request.user)
            except RFQ.DoesNotExist:
                pass

    @action(detail=True, methods=['get'], url_path='download')
    def download(self, request, pk=None):
        try:
            quote = self.get_object()
            buffer = BytesIO()
            doc = SimpleDocTemplate(
                buffer,
                pagesize=A4,
                rightMargin=40,
                leftMargin=40,
                topMargin=40,
                bottomMargin=28
            )
            elements = []
            styles = getSampleStyleSheet()
            
            title = Paragraph(f"<b>Quotation Response - {quote.id}</b>", styles['Title'])
            elements.append(title)
            elements.append(Spacer(1, 20))
            
            quote_info = Paragraph(
                f"""
                <b>RFQ ID:</b> {quote.rfq_id}<br/>
                <b>Vendor:</b> {quote.vendor_name} ({quote.vendor_id})<br/>
                <b>Base Cost:</b> ₹{quote.base_cost}<br/>
                <b>Total Cost (incl. taxes):</b> ₹{quote.total_cost}<br/>
                <b>Delivery Timeline:</b> {quote.delivery_timeline}<br/>
                <b>Warranty:</b> {quote.warranty or 'N/A'}<br/>
                <b>Remarks / Deviations:</b> {quote.remarks or 'None'}<br/>
                """,
                styles['BodyText']
            )
            elements.append(quote_info)
            elements.append(Spacer(1, 20))
            
            table_data = [
                ['Item/Field', 'Details'],
                ['Quotation ID', str(quote.id)],
                ['RFQ ID', str(quote.rfq_id)],
                ['Vendor Name', str(quote.vendor_name)],
                ['Vendor ID', str(quote.vendor_id)],
                ['Base Cost', f"₹{quote.base_cost}"],
                ['Total Cost', f"₹{quote.total_cost}"],
                ['Delivery Timeline', str(quote.delivery_timeline)],
                ['Warranty', str(quote.warranty or 'N/A')],
                ['Remarks', str(quote.remarks or 'None')],
            ]
            table = Table(table_data, colWidths=[200, 250])
            table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1b365d')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, 0), 12),
                ('GRID', (0, 0), (-1, -1), 1, colors.grey),
                ('BACKGROUND', (0, 1), (-1, -1), colors.whitesmoke),
                ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
            ]))
            elements.append(table)
            doc.build(elements)
            pdf = buffer.getvalue()
            buffer.close()
            
            response = HttpResponse(content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="Quotation_{quote.id}.pdf"'
            response.write(pdf)
            return response
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class BudgetViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    queryset = Budget.objects.all().order_by('id')
    serializer_class = BudgetSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    def perform_update(self, serializer):
        from decimal import Decimal
        from .models import BudgetRevisionLog
        instance = self.get_object()
        
        old_allocated = Decimal(str(instance.allocated))
        new_allocated = Decimal(str(serializer.validated_data.get('allocated', instance.allocated)))
        
        serializer.save()
        
        if old_allocated != new_allocated:
            remarks = self.request.data.get('remarks', self.request.data.get('notes', ''))
            BudgetRevisionLog.objects.create(
                budget=instance,
                previous_allocation=old_allocated,
                new_allocation=new_allocated,
                updated_by=self.request.user,
                remarks=remarks
            )

    @action(detail=True, methods=['get'], url_path='history')
    def history(self, request, pk=None):
        from .models import BudgetRevisionLog
        from .serializers import BudgetRevisionLogSerializer
        budget = self.get_object()
        revisions = BudgetRevisionLog.objects.filter(budget=budget).order_by('-created_at')
        serializer = BudgetRevisionLogSerializer(revisions, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], url_path='export')
    def export(self, request):
        try:
            format = request.query_params.get('format', 'xlsx')
            budgets = Budget.objects.all().order_by('id')
            data = [{
                'id': b.id,
                'fy': b.fy,
                'type': b.type,
                'tower': b.tower,
                'department': b.department,
                'category': b.category,
                'gl_code': b.gl_code,
                'period': b.period,
                'annual_budget': float(b.annual_budget),
                'allocated': float(b.allocated),
                'committed': float(b.committed),
                'actual': float(b.actual),
                'owner': b.owner,
                'status': b.status
            } for b in budgets]

            columns = [
                {'header': 'Budget ID', 'key': 'id'},
                {'header': 'Financial Year', 'key': 'fy'},
                {'header': 'Type', 'key': 'type'},
                {'header': 'Tower', 'key': 'tower'},
                {'header': 'Department', 'key': 'department'},
                {'header': 'Category', 'key': 'category'},
                {'header': 'GL Code', 'key': 'gl_code'},
                {'header': 'Period', 'key': 'period'},
                {'header': 'Annual Budget', 'key': 'annual_budget'},
                {'header': 'Allocated', 'key': 'allocated'},
                {'header': 'Committed', 'key': 'committed'},
                {'header': 'Actual', 'key': 'actual'},
                {'header': 'Owner', 'key': 'owner'},
                {'header': 'Status', 'key': 'status'}
            ]

            log_export('budgets', f"budgets_export_{int(datetime.now().timestamp())}.xlsx", 'xlsx', request.query_params)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Budgets"
            ws.append([col['header'] for col in columns])
            for row in data:
                ws.append([row.get(col['key'], '') for col in columns])

            buffer = BytesIO()
            wb.save(buffer)
            buffer.seek(0)

            return FileResponse(
                buffer,
                as_attachment=True,
                filename=f"budgets_export_{int(datetime.now().timestamp())}.xlsx",
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['post'], url_path='import')
    def import_budgets(self, request):
        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            return Response({'error': 'No file uploaded'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            rows = parse_uploaded_file(uploaded_file)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        file_type = uploaded_file.name.split('.')[-1].lower()
        log_id = log_import_start('budgets', uploaded_file.name, file_type, len(rows))

        validation_errors = []
        valid_rows = []

        for idx, row in enumerate(rows):
            row_idx = idx + 1
            row_errors = []

            b_id = row.get('id')
            if not b_id:
                row_errors.append("Missing Budget ID")
            fy = row.get('fy')
            if not fy:
                row_errors.append("Missing Financial Year")
            b_type = row.get('type')
            if not b_type:
                row_errors.append("Missing Type")
            dept = row.get('department')
            if not dept:
                row_errors.append("Missing Department")
            ann_bud = row.get('annual_budget')
            if ann_bud == '' or ann_bud is None:
                row_errors.append("Missing Annual Budget")

            if row_errors:
                err_msg = "; ".join(row_errors)
                validation_errors.append(f"Row {row_idx}: {err_msg}")
                log_import_failed_row(log_id, row_idx, row, err_msg)
            else:
                valid_rows.append((row, row_idx))

        if validation_errors:
            log_import_end(log_id, 'failed', 0, len(rows))
            return Response({
                'error': 'Import failed validation',
                'errors': validation_errors,
                'totalRows': len(rows),
                'processedRows': 0,
                'failedRows': len(rows)
            }, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        try:
            with transaction.atomic():
                for row, row_idx in valid_rows:
                    Budget.objects.update_or_create(
                        id=row['id'],
                        defaults={
                            'fy': row['fy'],
                            'type': row['type'],
                            'tower': row.get('tower', 'Tower A'),
                            'department': row['department'],
                            'category': row.get('category', 'Electrical'),
                            'gl_code': row.get('gl_code', 'GL-1000'),
                            'period': row.get('period', 'FY24'),
                            'annual_budget': float(row['annual_budget']),
                            'allocated': float(row.get('allocated', '0')),
                            'committed': float(row.get('committed', '0')),
                            'actual': float(row.get('actual', '0')),
                            'owner': row.get('owner', 'Manager'),
                            'status': row.get('status', 'draft')
                        }
                    )

            log_import_end(log_id, 'success', len(valid_rows), 0)
            return Response({
                'success': True,
                'message': f"Successfully imported {len(valid_rows)} budgets",
                'totalRows': len(rows),
                'processedRows': len(valid_rows),
                'failedRows': 0
            }, status=status.HTTP_200_OK)

        except Exception as e:
            log_import_end(log_id, 'failed', 0, len(rows))
            return Response({'error': f"Budget import error: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ExpenseViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    queryset = Expense.objects.all().order_by('-created_at')
    serializer_class = ExpenseSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    @action(detail=False, methods=['get'], url_path='export')
    def export(self, request):
        try:
            format = request.query_params.get('format', 'xlsx')
            expenses = Expense.objects.all().order_by('-created_at')
            data = [{
                'id': e.id,
                'category': e.category,
                'amount': float(e.amount),
                'date': e.date.isoformat() if isinstance(e.date, (date, datetime)) else str(e.date),
                'payment_mode': e.payment_mode,
                'status': e.status,
                'description': e.description or '',
                'approved_by': e.approved_by or '',
            } for e in expenses]

            columns = [
                {'header': 'Expense ID', 'key': 'id'},
                {'header': 'Category', 'key': 'category'},
                {'header': 'Amount', 'key': 'amount'},
                {'header': 'Date', 'key': 'date'},
                {'header': 'Payment Mode', 'key': 'payment_mode'},
                {'header': 'Status', 'key': 'status'},
                {'header': 'Description', 'key': 'description'},
                {'header': 'Approved By', 'key': 'approved_by'},
            ]

            log_export('expenses', f"expenses_export_{int(datetime.now().timestamp())}.xlsx", 'xlsx', request.query_params)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Expenses"
            ws.append([col['header'] for col in columns])
            for row in data:
                ws.append([row.get(col['key'], '') for col in columns])

            buffer = BytesIO()
            wb.save(buffer)
            buffer.seek(0)

            return FileResponse(
                buffer,
                as_attachment=True,
                filename=f"expenses_export_{int(datetime.now().timestamp())}.xlsx",
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'], url_path='status')
    def update_status(self, request, pk=None):
        try:
            expense = self.get_object()
            status_val = request.data.get('status')
            if not status_val:
                return Response({'error': 'status is required'}, status=status.HTTP_400_BAD_REQUEST)
            expense.status = status_val
            expense.approved_by = request.user.name if status_val == 'approved' else None
            expense.save()
            return Response({'message': f"Expense status updated to {status_val}"})
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class PaymentProposalViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    queryset = PaymentProposal.objects.all().order_by('-created_at')
    serializer_class = PaymentProposalSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    @action(detail=True, methods=['post'], url_path='process')
    def process_payment(self, request, pk=None):
        from workflows.engine import user_has_module_approve_permission
        from access_control.models import Role
        role_obj = Role.objects.filter(role_name=request.user.role, status='Active').first()
        has_global_pay = bool(role_obj and role_obj.can_manage_payments)
        if request.user.role != 'super_admin' and not (user_has_module_approve_permission(request.user, 'payments') or has_global_pay):
            return Response({'error': 'Permission denied. Payment management or approval permission required.'}, status=status.HTTP_403_FORBIDDEN)
        try:
            proposal = self.get_object()
            if proposal.status != 'approved':
                return Response({'error': 'Only approved proposals can be processed.'}, status=status.HTTP_400_BAD_REQUEST)
            
            utr_number = request.data.get('utr_number')
            if utr_number:
                proposal.utr_number = utr_number
            
            with transaction.atomic():
                proposal.status = 'paid'
                proposal.save()
                
                invoices_list = proposal.invoices
                if isinstance(invoices_list, str):
                    try:
                        invoices_list = json.loads(invoices_list)
                    except Exception:
                        invoices_list = [invoices_list]
                
                from workflows.engine import update_budget_consumption
                from utils.email_helper import send_vendor_payment_notification_email
                
                for inv_id in invoices_list:
                    try:
                        invoice = Invoice.objects.get(id=inv_id)
                        invoice.status = 'paid'
                        invoice.save()
                        
                        category = 'General'
                        tower = 'General'
                        po_id = invoice.po_id
                        try:
                            po = PurchaseOrder.objects.get(id=po_id)
                            category = po.category
                            tower = po.tower
                        except PurchaseOrder.DoesNotExist:
                            pass
                        
                        expense_id = f"EXP-{invoice.id}"
                        if not Expense.objects.filter(id=expense_id).exists():
                            Expense.objects.create(
                                id=expense_id,
                                category=category,
                                amount=invoice.total_amount,
                                date=timezone.now().date(),
                                payment_mode='NEFT',
                                description=f"Payment for Invoice {invoice.invoice_number} under PO {po_id}",
                                po_id=po_id,
                                invoice_id=invoice.id,
                                payment_proposal_id=proposal.id,
                                vendor=invoice.vendor_name,
                                tower=tower,
                                status='paid'
                            )
                        
                        update_budget_consumption(invoice, 'actualize')
                        
                    except Invoice.DoesNotExist:
                        pass
                
                # Trigger Vendor Notification
                try:
                    from vendors.models import Vendor
                    vendor = Vendor.objects.filter(id=proposal.vendor_id).first()
                    if vendor and vendor.email:
                        send_vendor_payment_notification_email(vendor.email, proposal.id, proposal.net_payable, utr_number or 'N/A')
                except Exception as e:
                    logger.error(f"Failed to send payment notification: {e}")
                
            serializer = self.get_serializer(proposal)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'], url_path='export')
    def export(self, request):
        try:
            format = request.query_params.get('format', 'xlsx')
            proposals = PaymentProposal.objects.all().order_by('id')
            data = [{
                'id': p.id,
                'vendor_name': p.vendor_name,
                'vendor_id': p.vendor_id,
                'total_amount': float(p.total_amount),
                'gst_amount': float(p.gst_amount),
                'retention_amount': float(p.retention_amount),
                'net_payable': float(p.net_payable),
                'due_date': p.due_date.isoformat() if isinstance(p.due_date, (date, datetime)) else str(p.due_date),
                'status': p.status,
                'created_by': p.created_by,
                'created_date': p.created_date.isoformat() if isinstance(p.created_date, (date, datetime)) else str(p.created_date)
            } for p in proposals]

            columns = [
                {'header': 'Proposal ID', 'key': 'id'},
                {'header': 'Vendor Name', 'key': 'vendor_name'},
                {'header': 'Vendor ID', 'key': 'vendor_id'},
                {'header': 'Total Amount', 'key': 'total_amount'},
                {'header': 'GST Amount', 'key': 'gst_amount'},
                {'header': 'Retention Amount', 'key': 'retention_amount'},
                {'header': 'Net Payable', 'key': 'net_payable'},
                {'header': 'Due Date', 'key': 'due_date'},
                {'header': 'Status', 'key': 'status'},
                {'header': 'Created By', 'key': 'created_by'},
                {'header': 'Created Date', 'key': 'created_date'}
            ]

            log_export('payments', f"payments_export_{int(datetime.now().timestamp())}.xlsx", 'xlsx', request.query_params)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Payment Proposals"
            ws.append([col['header'] for col in columns])
            for row in data:
                ws.append([row.get(col['key'], '') for col in columns])

            buffer = BytesIO()
            wb.save(buffer)
            buffer.seek(0)

            return FileResponse(
                buffer,
                as_attachment=True,
                filename=f"payments_export_{int(datetime.now().timestamp())}.xlsx",
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['get'], url_path='eligible-vendors')
    def eligible_vendors(self, request):
        try:
            from vendors.models import Vendor
            all_vendors = Vendor.objects.all()
            data = [{'id': str(v.id), 'name': v.name} for v in all_vendors]
            
            # Also include vendors from eligible invoices just in case they were deleted but still have invoices
            used_invoices = set()
            for proposal in PaymentProposal.objects.exclude(status='rejected'):
                invs = proposal.invoices or []
                if isinstance(invs, list):
                    for inv in invs:
                        if isinstance(inv, str):
                            used_invoices.add(inv)
                        elif isinstance(inv, dict) and 'invoice_id' in inv:
                            used_invoices.add(inv['invoice_id'])

            eligible_invoices = Invoice.objects.filter(status__in=['approved', 'verified']).exclude(id__in=used_invoices)
            eligible_vendors = eligible_invoices.values('vendor_id', 'vendor_name').distinct()
            
            existing_ids = {v.id for v in all_vendors}
            for ev in eligible_vendors:
                if str(ev['vendor_id']) not in existing_ids:
                    data.append({'id': str(ev['vendor_id']), 'name': ev['vendor_name']})
                    existing_ids.add(str(ev['vendor_id']))
                    
            return Response(data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)



from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import KeepTogether
from django.views.decorators.csrf import csrf_exempt
from rest_framework_simplejwt.authentication import JWTAuthentication
from django.http import Http404, HttpResponse, FileResponse
import os
from django.conf import settings
from pathlib import Path

def format_currency(val):
    if val is None:
        return "0"
    try:
        val_float = float(val)
        if val_float.is_integer():
            val_int = int(val_float)
            s = str(abs(val_int))
            if len(s) <= 3:
                res = s
            else:
                last_three = s[-3:]
                remaining = s[:-3]
                remaining_formatted = ""
                while len(remaining) > 2:
                    remaining_formatted = "," + remaining[-2:] + remaining_formatted
                    remaining = remaining[:-2]
                if remaining:
                    remaining_formatted = remaining + remaining_formatted
                res = remaining_formatted + "," + last_three
            return f"-{res}" if val_int < 0 else res
        else:
            return f"{val_float:,.2f}"
    except Exception:
        return str(val)

@csrf_exempt
def download_purchase_order(request, po_number):
    if request.method == 'OPTIONS':
        response = HttpResponse()
        response['Access-Control-Allow-Origin'] = '*'
        response['Access-Control-Allow-Headers'] = 'Authorization, Content-Type, Accept'
        response['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        return response

    if request.method != 'GET':
        return HttpResponse("Method not allowed", status=405)

    # Perform JWT authentication
    try:
        user_auth = JWTAuthentication().authenticate(request)
        if user_auth is None:
            return HttpResponse("Unauthorized", status=401)
    except Exception as e:
        return HttpResponse(f"Unauthorized: {str(e)}", status=401)

    try:
        order = PurchaseOrder.objects.get(id=po_number)
    except PurchaseOrder.DoesNotExist:
        raise Http404("Purchase Order not found")

    # Define paths
    base_dir = getattr(settings, 'BASE_DIR', None) or Path(__file__).resolve().parent.parent
    media_root = getattr(settings, 'MEDIA_ROOT', None) or os.path.join(base_dir, 'media')
    po_dir = os.path.join(media_root, 'purchase_orders')
    os.makedirs(po_dir, exist_ok=True)
    file_path = os.path.join(po_dir, f"{po_number}.pdf")

    # Always generate/overwrite to use latest data
    try:
        doc = SimpleDocTemplate(
            file_path,
            pagesize=A4,
            rightMargin=36,
            leftMargin=36,
            topMargin=36,
            bottomMargin=36
        )

        elements = []
        styles = getSampleStyleSheet()

        header_title_style = ParagraphStyle(
            'HeaderTitle',
            parent=styles['Normal'],
            fontName='Times-Bold',
            fontSize=16,
            leading=18,
            alignment=1,
            textColor=colors.black
        )
        
        header_address_style = ParagraphStyle(
            'HeaderAddress',
            parent=styles['Normal'],
            fontName='Times-Roman',
            fontSize=10,
            leading=12,
            alignment=1,
            textColor=colors.black
        )
        
        po_title_style = ParagraphStyle(
            'POTitle',
            parent=styles['Normal'],
            fontName='Times-Roman',
            fontSize=16,
            leading=20,
            alignment=0,
            textColor=colors.black
        )
        
        po_details_style = ParagraphStyle(
            'PODetails',
            parent=styles['Normal'],
            fontName='Times-Roman',
            fontSize=10,
            leading=12,
            textColor=colors.black
        )
        
        label_style = ParagraphStyle(
            'GridLabel',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=9,
            leading=11,
            textColor=colors.HexColor('#374151')
        )
        
        value_style = ParagraphStyle(
            'GridValue',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=9,
            leading=11,
            textColor=colors.HexColor('#1F2937')
        )
        
        table_header_style = ParagraphStyle(
            'TableHeader',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=9,
            leading=11,
            alignment=0,
            textColor=colors.white
        )
        
        table_header_style_center = ParagraphStyle(
            'TableHeaderCenter',
            parent=table_header_style,
            alignment=1
        )

        table_header_style_right = ParagraphStyle(
            'TableHeaderRight',
            parent=table_header_style,
            alignment=2
        )

        table_cell_style = ParagraphStyle(
            'TableCell',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=9,
            leading=11,
            textColor=colors.HexColor('#1F2937')
        )
        
        table_cell_style_center = ParagraphStyle(
            'TableCellCenter',
            parent=table_cell_style,
            alignment=1
        )

        table_cell_style_right = ParagraphStyle(
            'TableCellRight',
            parent=table_cell_style,
            alignment=2
        )

        # Header
        elements.append(Paragraph("FIRST INTERNATIONAL FINANCIAL CENTRE CONDOMINIUM", header_title_style))
        elements.append(Spacer(1, 4))
        elements.append(Paragraph("Plot No.C54 & 55, Block \"G\", BKC, Bandra (E), Mumbai - 400098", header_address_style))
        elements.append(Spacer(1, 8))
        
        # Divider Line
        divider = Table([[""]], colWidths=[520], rowHeights=[1])
        divider.setStyle(TableStyle([
            ('LINEBELOW', (0,0), (-1,-1), 1, colors.black),
            ('BOTTOMPADDING', (0,0), (-1,-1), 0),
            ('TOPPADDING', (0,0), (-1,-1), 0),
        ]))
        elements.append(divider)
        elements.append(Spacer(1, 10))

        # PO Title
        elements.append(Paragraph("PURCHASE ORDER", po_title_style))
        elements.append(Spacer(1, 10))

        # PO Details row
        created_date_str = ""
        if hasattr(order, 'created_at') and order.created_at:
            created_date_str = order.created_at.strftime('%d/%m/%Y')
        elif hasattr(order, 'start_date') and order.start_date:
            created_date_str = order.start_date.strftime('%d/%m/%Y')
        else:
            created_date_str = datetime.now().strftime('%d/%m/%Y')

        po_type = getattr(order, 'type', 'PO').upper()

        po_details_data = [
            [
                Paragraph(f"Order ID: {order.id}", po_details_style),
                Paragraph(f"Type: {po_type}", po_details_style),
                Paragraph(f"Created: {created_date_str}", po_details_style)
            ]
        ]
        po_details_table = Table(po_details_data, colWidths=[180, 160, 180])
        po_details_table.setStyle(TableStyle([
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('BOTTOMPADDING', (0,0), (-1,-1), 0),
            ('TOPPADDING', (0,0), (-1,-1), 0),
        ]))
        elements.append(po_details_table)
        elements.append(Spacer(1, 12))

        # Billing Box
        elements.append(Paragraph("<b>Billing & Delivery Address</b>", styles['Normal']))
        elements.append(Spacer(1, 8))
        
        address_lines = [
            "First International Financial Centre Condominium",
            "First International Financial Centre",
            "Plot No.C54 & 55, Block \"G\", BKC,",
            "Bandra (E), Mumbai - 400098"
        ]
        address_html = "<br/>".join(address_lines)
        address_box_style = ParagraphStyle(
            'AddressBoxText',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=9,
            leading=13,
            textColor=colors.HexColor('#4B5563')
        )
        address_table_data = [[Paragraph(address_html, address_box_style)]]
        address_table = Table(address_table_data, colWidths=[520])
        address_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,-1), colors.white),
            ('BOX', (0,0), (-1,-1), 0.5, colors.HexColor('#E5E7EB')),
            ('TOPPADDING', (0,0), (-1,-1), 8),
            ('BOTTOMPADDING', (0,0), (-1,-1), 8),
            ('LEFTPADDING', (0,0), (-1,-1), 10),
            ('RIGHTPADDING', (0,0), (-1,-1), 10),
        ]))
        elements.append(address_table)
        elements.append(Spacer(1, 12))

        # Grid details
        start_date_str = order.start_date.strftime('%d/%m/%Y') if isinstance(order.start_date, (date, datetime)) else str(order.start_date)
        end_date_str = order.end_date.strftime('%d/%m/%Y') if isinstance(order.end_date, (date, datetime)) else str(order.end_date)
        status_str = getattr(order, 'status', '').upper()
        linked_rfq_str = getattr(order, 'linked_rfq', '') or '-'

        vendor_grid_data = [
            [
                Paragraph("<b>Vendor</b>", label_style), Paragraph(getattr(order, 'vendor_name', ''), value_style),
                Paragraph("<b>Vendor ID</b>", label_style), Paragraph(getattr(order, 'vendor', ''), value_style)
            ],
            [
                Paragraph("<b>Category</b>", label_style), Paragraph(getattr(order, 'category', ''), value_style),
                Paragraph("<b>Tower</b>", label_style), Paragraph(getattr(order, 'tower', ''), value_style)
            ],
            [
                Paragraph("<b>Start Date</b>", label_style), Paragraph(start_date_str, value_style),
                Paragraph("<b>End Date</b>", label_style), Paragraph(end_date_str, value_style)
            ],
            [
                Paragraph("<b>Status</b>", label_style), Paragraph(status_str, value_style),
                Paragraph("<b>Linked RFQ</b>", label_style), Paragraph(linked_rfq_str, value_style)
            ]
        ]
        vendor_grid_table = Table(vendor_grid_data, colWidths=[100, 160, 100, 160])
        vendor_grid_table.setStyle(TableStyle([
            ('BOX', (0,0), (-1,-1), 0.5, colors.HexColor('#E5E7EB')),
            ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#E5E7EB')),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('TOPPADDING', (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
            ('LEFTPADDING', (0,0), (-1,-1), 8),
            ('RIGHTPADDING', (0,0), (-1,-1), 8),
        ]))
        elements.append(vendor_grid_table)
        elements.append(Spacer(1, 12))

        # Item table
        item_rows = []
        items_list = getattr(order, 'items', [])
        if isinstance(items_list, str):
            try:
                items_list = json.loads(items_list)
            except Exception:
                items_list = []

        for idx, itm in enumerate(items_list):
            i_name = itm.get('name') or itm.get('item_name') or itm.get('description') or 'Item'
            qty = itm.get('qty') or itm.get('quantity') or 0
            uom = itm.get('uom') or itm.get('unit') or 'Nos'
            rate = itm.get('rate') or itm.get('price') or 0
            amount = itm.get('amount') or (float(qty) * float(rate))
            item_rows.append((idx + 1, i_name, qty, uom, rate, amount))

        item_table_data = [
            [
                Paragraph("<b>#</b>", table_header_style_center),
                Paragraph("<b>Item/Service Name</b>", table_header_style),
                Paragraph("<b>Qty</b>", table_header_style_right),
                Paragraph("<b>UOM</b>", table_header_style_center),
                Paragraph("<b>Rate (INR)</b>", table_header_style_right),
                Paragraph("<b>Amount (INR)</b>", table_header_style_right)
            ]
        ]
        for r in item_rows:
            item_table_data.append([
                Paragraph(str(r[0]), table_cell_style_center),
                Paragraph(str(r[1]), table_cell_style),
                Paragraph(format_currency(r[2]), table_cell_style_right),
                Paragraph(str(r[3]), table_cell_style_center),
                Paragraph(format_currency(r[4]), table_cell_style_right),
                Paragraph(format_currency(r[5]), table_cell_style_right)
            ])

        item_table = Table(item_table_data, colWidths=[30, 240, 50, 50, 75, 75])
        item_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1B365D')),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('GRID', (0,0), (-1,-1), 0.5, colors.HexColor('#E5E7EB')),
            ('TOPPADDING', (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
            ('LEFTPADDING', (0,0), (-1,-1), 6),
            ('RIGHTPADDING', (0,0), (-1,-1), 6),
        ]))
        elements.append(item_table)
        elements.append(Spacer(1, 12))

        # Financial Calculations
        from decimal import Decimal
        subtotal = Decimal(str(getattr(order, 'total_value', Decimal('0.00'))))
        taxes = Decimal(str(getattr(order, 'taxes', Decimal('0.00'))))
        retention_percent = Decimal(str(getattr(order, 'retention_percent', 0)))
        retention_amount = -(subtotal * retention_percent / Decimal('100')) if retention_percent else Decimal('0.00')
        total = Decimal(str(getattr(order, 'net_value', Decimal('0.00'))))

        summary_data = [
            [Paragraph("<b>Subtotal</b>", label_style), Paragraph(format_currency(subtotal), table_cell_style_right)],
            [Paragraph("<b>Taxes</b>", label_style), Paragraph(format_currency(taxes), table_cell_style_right)]
        ]
        if retention_percent:
            summary_data.append([
                Paragraph(f"<b>Retention ({retention_percent}%)</b>", label_style),
                Paragraph(format_currency(retention_amount), table_cell_style_right)
            ])
        summary_data.append([
            Paragraph("<b>Total</b>", label_style),
            Paragraph(format_currency(total), table_cell_style_right)
        ])

        summary_table = Table(summary_data, colWidths=[120, 80])
        summary_table.setStyle(TableStyle([
            ('BOX', (0,0), (-1,-1), 0.5, colors.HexColor('#E5E7EB')),
            ('INNERGRID', (0,0), (-1,-1), 0.5, colors.HexColor('#E5E7EB')),
            ('BACKGROUND', (0,0), (-1,-1), colors.HexColor('#F9FAFB')),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('TOPPADDING', (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
            ('LEFTPADDING', (0,0), (-1,-1), 8),
            ('RIGHTPADDING', (0,0), (-1,-1), 8),
        ]))

        summary_wrapper_data = [["", summary_table]]
        summary_wrapper = Table(summary_wrapper_data, colWidths=[320, 200])
        summary_wrapper.setStyle(TableStyle([
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('BOTTOMPADDING', (0,0), (-1,-1), 0),
            ('TOPPADDING', (0,0), (-1,-1), 0),
        ]))
        elements.append(summary_wrapper)
        elements.append(Spacer(1, 12))

        # Terms
        terms_data = [
            [
                Paragraph("<b>Terms & Conditions</b>", table_header_style),
                Paragraph("<b>Details</b>", table_header_style)
            ],
            [
                Paragraph("Terms & Conditions", table_cell_style),
                Paragraph("-", table_cell_style)
            ]
        ]
        terms_table = Table(terms_data, colWidths=[150, 370])
        terms_table.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#1B365D')),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('GRID', (0,0), (-1,-1), 0.5, colors.HexColor('#E5E7EB')),
            ('TOPPADDING', (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
            ('LEFTPADDING', (0,0), (-1,-1), 8),
            ('RIGHTPADDING', (0,0), (-1,-1), 8),
        ]))
        elements.append(terms_table)
        elements.append(Spacer(1, 16))

        # Signatures
        # 1. Helper function to clean role names
        def format_role_name(role):
            if not role:
                return ""
            role_lower = role.lower()
            if role_lower in ('cxo_citi', 'cxo_emb', 'cxo'):
                return 'CXO'
            return role_lower.replace('_', ' ').replace('-', ' ').title()

        # 2. Fetch Workflow Instance and Steps from the DB
        from workflows.models import WorkflowInstance, WorkflowStep
        steps = []
        wi = WorkflowInstance.objects.filter(module='orders', entity_id=str(order.id)).first()
        if not wi and order.linked_rfq:
            wi = WorkflowInstance.objects.filter(module='rfqs', entity_id=str(order.linked_rfq)).first()
        
        if wi:
            steps = list(WorkflowStep.objects.filter(instance=wi).order_by('step_sequence'))

        # Fallback to dynamic site workflow rules if no instance steps exist yet
        if not steps:
            from workflows.models import WorkflowRule
            rules_qs = WorkflowRule.objects.filter(module='orders')
            if getattr(order, 'site_id', None):
                site_rules = rules_qs.filter(site_id=order.site_id)
                if site_rules.exists():
                    rules_qs = site_rules
                else:
                    rules_qs = rules_qs.filter(site__isnull=True)
            else:
                rules_qs = rules_qs.filter(site__isnull=True)

            rules_list = list(rules_qs.order_by('step_sequence'))
            class MockStep:
                def __init__(self, role, status='pending', actioned_at=None):
                    self.assigned_role_name = role
                    self.status = status
                    self.actioned_at = actioned_at

            if rules_list:
                steps = [MockStep(r.required_role_name) for r in rules_list]
            else:
                steps = [
                    MockStep('Authorized Signatory'),
                    MockStep('Approver')
                ]

        # 3. Load workflow history for timestamp matching/fallback
        history = []
        if order.linked_rfq:
            try:
                from procurement.models import RFQ
                rfq = RFQ.objects.filter(id=order.linked_rfq).first()
                if rfq and rfq.workflow_history:
                    rfq_hist = rfq.workflow_history
                    if isinstance(rfq_hist, str):
                        try:
                            history.extend(json.loads(rfq_hist))
                        except Exception:
                            pass
                    elif isinstance(rfq_hist, list):
                        history.extend(rfq_hist)
            except Exception:
                pass

        if order.workflow_history:
            if isinstance(order.workflow_history, str):
                try:
                    history.extend(json.loads(order.workflow_history))
                except Exception:
                    pass
            elif isinstance(order.workflow_history, list):
                history.extend(order.workflow_history)

        # Parse history entries that are approvals or submissions
        from django.contrib.auth import get_user_model
        User = get_user_model()
        approved_entries = []
        for entry in history:
            action = entry.get('action', '').lower()
            if 'approve' in action or 'submit' in action or 'recommend' in action:
                role = entry.get('role')
                if not role and entry.get('user'):
                    try:
                        u = User.objects.filter(email=entry.get('user')).first()
                        if u:
                            role = u.role
                    except Exception:
                        pass
                if role:
                    approved_entries.append({
                        'role': role.lower(),
                        'action': action,
                        'timestamp': entry.get('timestamp')
                    })

        # 4. Generate Row Content dynamically to always match exactly 4 predefined boxes
        row_headers = []
        row_roles = []
        row_timestamps = []

        # Build signature blocks dynamically from WorkflowSteps if present, else fallback
        if steps:
            stage_labels = ['Prepared By', 'Checked By', 'Verified By', 'Approved By']
            signature_blocks = []
            for idx, st in enumerate(steps):
                lbl = stage_labels[idx] if idx < len(stage_labels) else f"Stage {idx + 1}"
                role_disp = getattr(st, 'stage_name', None) or format_role_name(st.assigned_role_name)
                signature_blocks.append({
                    'label': lbl,
                    'role_display': role_disp,
                    'search_roles': [st.assigned_role_name.lower().replace(' ', '_')],
                    'step_obj': st
                })
        else:
            signature_blocks = [
                {'label': 'Prepared By', 'role_display': 'Procurement Manager', 'search_roles': ['procurement_manager']},
                {'label': 'Checked By', 'role_display': 'Facility Manager', 'search_roles': ['facility_manager']},
                {'label': 'Verified By', 'role_display': 'Project Head', 'search_roles': ['project_head']},
                {'label': 'Approved By', 'role_display': 'CXO', 'search_roles': ['cxo', 'cxo_citi', 'cxo_emb']}
            ]

        for block in signature_blocks:
            row_headers.append(Paragraph(f"<b>{block['label']}</b>", table_cell_style_center))
            row_roles.append(Paragraph(block['role_display'], table_cell_style_center))
            
            ts_display = "Pending"
            dt = None
            
            # Step 1: Search specifically for the exact roles first (like UI does)
            matched_entry = None
            for ae in approved_entries:
                ae_role = ae['role'].lower().replace(' ', '_')
                if ae_role in block['search_roles']:
                    matched_entry = ae
                    break
            
            # Step 2: Fallback for Procurement Manager if no exact role match was found
            if not matched_entry and block['role_display'] == 'Procurement Manager':
                for ae in approved_entries:
                    if ae.get('action', '').lower() == 'submitted':
                        matched_entry = ae
                        break

            if matched_entry:
                hist_ts = matched_entry['timestamp']
                if hist_ts:
                    try:
                        from django.utils.dateparse import parse_datetime
                        dt = parse_datetime(hist_ts)
                    except Exception:
                        pass

            if dt:
                try:
                    from datetime import timezone, timedelta
                    from django.utils import timezone as dj_timezone
                    ist_tz = timezone(timedelta(hours=5, minutes=30))
                    if not dj_timezone.is_aware(dt):
                        dt = dj_timezone.make_aware(dt)
                    dt_ist = dt.astimezone(ist_tz)
                    ts_display = dt_ist.strftime('%d-%b-%Y %H:%M')
                except Exception as e:
                    ts_display = f"Err: {str(e)}"

            row_timestamps.append(Paragraph(ts_display, table_cell_style_center))

        num_cols = 4
        col_width = 520.0 / num_cols
        col_widths = [col_width] * num_cols

        signature_data = [
            row_headers,
            row_roles,
            row_timestamps
        ]

        signature_table = Table(signature_data, colWidths=col_widths)
        signature_table.setStyle(TableStyle([
            ('GRID', (0,0), (-1,-1), 0.5, colors.HexColor('#E5E7EB')),
            ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#F9FAFB')),
            ('BACKGROUND', (0,2), (-1,2), colors.HexColor('#F9FAFB')),
            ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ('ALIGN', (0,0), (-1,-1), 'CENTER'),
            ('TOPPADDING', (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
        ]))
        elements.append(KeepTogether(signature_table))

        doc.build(elements)

    except Exception as e:
        return HttpResponse(f"Error generating PDF: {str(e)}", status=500)

    # Return file response
    response = FileResponse(
        open(file_path, "rb"),
        as_attachment=True,
        filename=f"{po_number}.pdf",
        content_type="application/pdf"
    )
    response['Access-Control-Allow-Origin'] = '*'
    response['Access-Control-Allow-Headers'] = 'Authorization, Content-Type, Accept'
    response['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
    return response


class ItemCategoryViewSet(viewsets.ModelViewSet):
    queryset = ItemCategory.objects.filter(is_active=True).order_by('name')
    serializer_class = ItemCategorySerializer
    permission_classes = [IsAuthenticated]


class AuctionViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    from .models import Auction
    from .serializers import AuctionSerializer
    queryset = Auction.objects.all().order_by('-created_at')
    serializer_class = AuctionSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    def get_queryset(self):
        user = self.request.user
        if getattr(user, 'role', '') == 'vendor':
            from .models import Auction
            from vendors.models import Vendor
            qs = Auction.objects.all().order_by('-created_at')
            vendor_obj = Vendor.objects.filter(email__iexact=user.email).first()
            v_id = str(vendor_obj.id) if vendor_obj else str(user.id)
            if vendor_obj and vendor_obj.site_id:
                qs = qs.filter(Q(site_id=vendor_obj.site_id) | Q(site__isnull=True))
            # Show auctions where vendor is invited, or open auctions with no specific vendor list
            matched_ids = []
            for a in qs:
                v_list = a.vendors or []
                if not v_list:
                    matched_ids.append(a.id)
                elif any(str(v.get('vendor_id') or v.get('vendorId') or '') == v_id for v in v_list if isinstance(v, dict)):
                    matched_ids.append(a.id)
            return qs.filter(id__in=matched_ids)
        return super().get_queryset()

    def _notify_invited_vendors(self, auction, event_type='invited'):
        try:
            from core.models import Notification
            from vendors.models import Vendor
            from django.contrib.auth import get_user_model
            User = get_user_model()

            v_list = auction.vendors or []
            vendor_ids = [
                str(v.get('vendor_id') or v.get('vendorId'))
                for v in v_list
                if isinstance(v, dict) and (v.get('vendor_id') or v.get('vendorId'))
            ]
            if not vendor_ids:
                return

            vendor_emails = list(
                Vendor.objects.filter(id__in=vendor_ids)
                .exclude(email__isnull=True)
                .exclude(email__exact='')
                .values_list('email', flat=True)
            )
            if not vendor_emails:
                return

            users = User.objects.filter(email__in=vendor_emails)
            if event_type == 'live':
                title = f"Auction Live Now: {auction.title}"
                message = f"Auction {auction.id} ({auction.title}) is now LIVE! Enter the auction room to place your bids."
            else:
                start_str = auction.start_time.strftime('%d %b %Y, %I:%M %p') if auction.start_time else 'Scheduled'
                title = f"Auction Invitation: {auction.title}"
                message = f"You are invited to participate in auction {auction.id} ({auction.title}). Mode: {auction.auction_mode}. Starts: {start_str}."

            for u in users:
                Notification.objects.create(
                    user=u,
                    title=title,
                    message=message,
                    link_url="/procurement/auctions",
                    is_read=False,
                )
        except Exception:
            pass

    def perform_create(self, serializer):
        user = self.request.user
        extra_kwargs = {'created_by': user.email}
        if user.role != 'super_admin':
            profile = getattr(user, 'profile', None)
            if profile and profile.site_id:
                extra_kwargs['site_id'] = profile.site_id
        else:
            req_site = self.request.data.get('site_id') or self.request.data.get('site')
            if req_site:
                extra_kwargs['site_id'] = req_site
        auction = serializer.save(**extra_kwargs)
        self._notify_invited_vendors(auction, 'invited')

    @action(detail=True, methods=['post'])
    def start(self, request, pk=None):
        auction = self.get_object()
        if auction.status not in ('scheduled', 'paused'):
            return Response({'error': f'Cannot start auction in {auction.status} state.'}, status=status.HTTP_400_BAD_REQUEST)
        from django.utils import timezone as dj_tz
        auction.status = 'live'
        auction.started_by = request.user.email
        if not auction.started_at:
            auction.started_at = dj_tz.now()
        auction.save()
        self._notify_invited_vendors(auction, 'live')
        return Response(self.get_serializer(auction).data)

    @action(detail=True, methods=['post'])
    def pause(self, request, pk=None):
        auction = self.get_object()
        if auction.status != 'live':
            return Response({'error': 'Only live auctions can be paused.'}, status=status.HTTP_400_BAD_REQUEST)
        auction.status = 'paused'
        auction.save(update_fields=['status'])
        return Response(self.get_serializer(auction).data)

    @action(detail=True, methods=['post'])
    def extend(self, request, pk=None):
        auction = self.get_object()
        minutes = int(request.data.get('minutes', 15))
        from datetime import timedelta
        auction.end_time = auction.end_time + timedelta(minutes=minutes)
        auction.save(update_fields=['end_time'])
        return Response(self.get_serializer(auction).data)

    @action(detail=True, methods=['post'])
    def close(self, request, pk=None):
        auction = self.get_object()
        auction.status = 'closed'
        auction.save(update_fields=['status'])
        return Response(self.get_serializer(auction).data)

    @action(detail=True, methods=['post'], url_path='place-bid')
    def place_bid(self, request, pk=None):
        from .models import Auction, BidLog
        from decimal import Decimal
        from datetime import timedelta
        from django.utils import timezone as dj_tz

        auction = Auction.objects.filter(id=pk).first()
        if not auction:
            return Response({'error': 'Auction not found.'}, status=status.HTTP_404_NOT_FOUND)
        if auction.status != 'live':
            return Response({'error': f'Auction is currently {auction.status}. Bids are only accepted when live.'}, status=status.HTTP_400_BAD_REQUEST)

        now = dj_tz.now()
        if now < auction.start_time:
            return Response({'error': 'Auction has not started yet.'}, status=status.HTTP_400_BAD_REQUEST)
        if now > auction.end_time:
            auction.status = 'closed'
            auction.save(update_fields=['status'])
            return Response({'error': 'Auction has ended. No further bids are accepted.'}, status=status.HTTP_400_BAD_REQUEST)

        bid_amount = Decimal(str(request.data.get('bid_amount', 0)))
        vendor_id = str(request.data.get('vendor_id') or request.user.id)
        vendor_name = request.data.get('vendor_name') or getattr(request.user, 'name', '') or request.user.email

        if auction.reserve_price is not None:
            if auction.auction_mode == 'upward' and bid_amount < auction.reserve_price:
                return Response({'error': f'Bid must be at least the reserve price of ₹{auction.reserve_price:,.2f}.'}, status=status.HTTP_400_BAD_REQUEST)
            if auction.auction_mode == 'reverse' and bid_amount > auction.reserve_price:
                return Response({'error': f'Bid cannot exceed the reserve price of ₹{auction.reserve_price:,.2f}.'}, status=status.HTTP_400_BAD_REQUEST)

        min_step = Decimal(str(auction.min_bid_step or 0))
        if auction.auction_mode == 'upward':
            own_best = BidLog.objects.filter(rfq_id=auction.id, vendor_id=vendor_id, status='Valid').order_by('-bid_amount').first()
            if own_best and bid_amount < own_best.bid_amount + min_step:
                return Response({'error': f'Your new bid must be at least ₹{(own_best.bid_amount + min_step):,.2f}.'}, status=status.HTTP_400_BAD_REQUEST)
            if own_best and bid_amount <= own_best.bid_amount:
                return Response({'error': f'Your new bid must be higher than your previous bid of ₹{own_best.bid_amount:,.2f}.'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            own_best = BidLog.objects.filter(rfq_id=auction.id, vendor_id=vendor_id, status='Valid').order_by('bid_amount').first()
            if own_best and bid_amount > own_best.bid_amount - min_step:
                return Response({'error': f'Your new bid must be at most ₹{(own_best.bid_amount - min_step):,.2f}.'}, status=status.HTTP_400_BAD_REQUEST)
            if own_best and bid_amount >= own_best.bid_amount:
                return Response({'error': f'Your new bid must be lower than your previous bid of ₹{own_best.bid_amount:,.2f}.'}, status=status.HTTP_400_BAD_REQUEST)

        BidLog.objects.create(rfq_id=auction.id, vendor_id=vendor_id, vendor_name=vendor_name, bid_amount=bid_amount, status='Valid')

        # Anti-sniping auto-extension
        if auction.auto_extend_minutes and (auction.end_time - now).total_seconds() <= auction.auto_extend_minutes * 60:
            auction.end_time = auction.end_time + timedelta(minutes=auction.auto_extend_minutes)
            auction.save(update_fields=['end_time'])

        return Response({'message': 'Bid placed successfully.', 'bid_amount': float(bid_amount), 'end_time': auction.end_time})

    @action(detail=True, methods=['get'], url_path='live-room')
    def live_room(self, request, pk=None):
        from .models import Auction, BidLog
        from django.utils import timezone as dj_tz

        auction = Auction.objects.filter(id=pk).first()
        if not auction:
            return Response({'error': 'Auction not found.'}, status=status.HTTP_404_NOT_FOUND)

        order_by = '-bid_amount' if auction.auction_mode == 'upward' else 'bid_amount'
        valid_bids = BidLog.objects.filter(rfq_id=auction.id, status='Valid').order_by(order_by, 'timestamp')

        leaderboard = []
        seen_vendors = set()
        for bid in valid_bids:
            if bid.vendor_id in seen_vendors:
                continue
            seen_vendors.add(bid.vendor_id)
            rank_num = len(leaderboard) + 1
            rank_prefix = 'H' if auction.auction_mode == 'upward' else 'L'
            leaderboard.append({
                'rank': rank_num,
                'rank_label': f'{rank_prefix}{rank_num}',
                'vendor_id': bid.vendor_id,
                'vendor_name': bid.vendor_name,
                'bid_amount': float(bid.bid_amount),
                'timestamp': bid.timestamp,
            })

        now = dj_tz.now()
        time_remaining = max(0, int((auction.end_time - now).total_seconds())) if auction.end_time else 0
        is_vendor = getattr(request.user, 'role', '') == 'vendor'
        vendor_id = str(request.query_params.get('vendor_id') or request.user.id)
        my_entry = next((e for e in leaderboard if str(e['vendor_id']) == vendor_id), None)

        return Response({
            'auction': self.get_serializer(auction).data,
            'time_remaining_seconds': time_remaining,
            'total_bidders': len(leaderboard),
            'user_rank_label': my_entry['rank_label'] if my_entry else None,
            'user_bid_amount': my_entry['bid_amount'] if my_entry else None,
            'leaderboard': [] if is_vendor else leaderboard,
        })

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def award(self, request, pk=None):
        from .models import Indent, PurchaseOrder
        from .serializers import PurchaseOrderSerializer
        from decimal import Decimal
        from datetime import date, timedelta
        from django.utils import timezone as dj_tz

        auction = self.get_object()
        vendor_id = request.data.get('vendor_id')
        vendor_name = request.data.get('vendor_name') or 'Selected Vendor'
        winning_amount = Decimal(str(request.data.get('winning_amount') or 0))
        gst_percent = Decimal(str(request.data.get('gst_percent') or 18))
        payment_terms = request.data.get('payment_terms') or 'Net 30 Days'
        delivery_date = request.data.get('delivery_date') or (date.today() + timedelta(days=14)).isoformat()
        remarks = request.data.get('remarks') or f"Awarded from Live Auction {auction.id}"

        auction.winner_vendor_id = vendor_id
        auction.winner_vendor_name = vendor_name
        auction.winning_amount = winning_amount
        auction.status = 'awarded'
        auction.save()

        # Build PO line items from linked Indent if available, else from auction title
        po_items = []
        linked_indent = Indent.objects.filter(id=auction.rfq_id).first() if auction.rfq_id else None
        if linked_indent and isinstance(linked_indent.items, list) and len(linked_indent.items) > 0:
            total_qty = sum(float(it.get('quantity') or it.get('qty') or 1) for it in linked_indent.items) or 1
            for it in linked_indent.items:
                qty = float(it.get('quantity') or it.get('qty') or 1)
                rate = float(it.get('rate') or it.get('unit_price') or it.get('estimated_unit_cost') or (float(winning_amount) / total_qty))
                amt = round(qty * rate, 2)
                name = it.get('itemName') or it.get('item_name') or it.get('name') or auction.title
                item_id = it.get('itemId') or it.get('item_id') or it.get('id') or auction.id
                uom = it.get('uom') or 'Unit'
                po_items.append({
                    'itemId': item_id,
                    'item_id': item_id,
                    'itemName': name,
                    'item_name': name,
                    'quantity': qty,
                    'uom': uom,
                    'rate': round(rate, 2),
                    'unit_price': round(rate, 2),
                    'amount': amt,
                    'total': amt,
                    'deliveredQty': 0,
                })
        else:
            po_items = [{
                'itemId': auction.id,
                'item_id': auction.id,
                'itemName': auction.title,
                'item_name': auction.title,
                'quantity': 1,
                'uom': 'Lot',
                'rate': float(winning_amount),
                'unit_price': float(winning_amount),
                'amount': float(winning_amount),
                'total': float(winning_amount),
                'deliveredQty': 0,
            }]

        gst_amount = (winning_amount * gst_percent / Decimal('100')).quantize(Decimal('0.01'))
        net_value = (winning_amount + gst_amount).quantize(Decimal('0.01'))
        po_id = f"PO-{int(dj_tz.now().timestamp())}"

        po = PurchaseOrder.objects.create(
            id=po_id,
            site=auction.site,
            type='material',
            vendor=str(vendor_id or ''),
            vendor_name=vendor_name,
            linked_rfq=auction.rfq_id or auction.id,
            start_date=date.today(),
            end_date=delivery_date,
            items=po_items,
            total_value=winning_amount,
            taxes=gst_amount,
            net_value=net_value,
            category=getattr(linked_indent, 'category', 'General') if linked_indent else 'General',
            tower=getattr(linked_indent, 'tower', '') if linked_indent else '',
            status='pending_approval',
            created_by=request.user.email,
        )

        try:
            from workflows.models import WorkflowRule
            from workflows.engine import initialize_workflow
            if WorkflowRule.objects.filter(module='orders').exists():
                initialize_workflow('orders', po.id, request.user)
                po.refresh_from_db()
        except Exception as wf_err:
            import logging
            logging.getLogger(__name__).warning(f"Optional PO workflow init skipped: {wf_err}")

        return Response({
            'auction': self.get_serializer(auction).data,
            'po': PurchaseOrderSerializer(po).data,
            'message': f'Auction awarded and Purchase Order {po.id} created.',
        })