from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet
from rest_framework.parsers import MultiPartParser, FormParser
from .models import DocumentationItem, Notification
from .serializers import DocumentationItemSerializer, NotificationSerializer
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework import status
from django.db.models import Sum, Avg, Count, Q
from procurement.models import PurchaseOrder, Budget, Indent, Invoice, RFQ
from vendors.models import Vendor, RateContract
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet
from rest_framework.parsers import MultiPartParser, FormParser
from .models import DocumentationItem, Notification
from .serializers import DocumentationItemSerializer, NotificationSerializer
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework import status
from django.db.models import Sum, Avg, Count, Q
from procurement.models import PurchaseOrder, Budget, Indent, Invoice, RFQ
from vendors.models import Vendor, RateContract
from inventory.models import Item, GRN
from organizations.models import Organization, Site, Department
from django.utils import timezone
from datetime import timedelta
import re

from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
import os
import urllib.request
import json
import ssl

class DocumentationViewSet(ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = DocumentationItemSerializer
    parser_classes = [MultiPartParser, FormParser]
    queryset = DocumentationItem.objects.all()

class NotificationViewSet(ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = NotificationSerializer

    def get_queryset(self):
        return Notification.objects.filter(user=self.request.user)

    @action(detail=False, methods=['post'])
    def mark_all_read(self, request):
        self.get_queryset().filter(is_read=False).update(is_read=True)
        return Response({'status': 'All notifications marked as read'})

    @action(detail=True, methods=['post'])
    def mark_read(self, request, pk=None):
        notification = self.get_object()
        notification.is_read = True
        notification.save()
        return Response({'status': 'Notification marked as read'})

class FileUploadView(APIView):
    permission_classegeners = [IsAuthenticated]

    def post(self, request):
        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            return Response({'error': 'No file uploaded'}, status=status.HTTP_400_BAD_REQUEST)
        
        path = default_storage.save(os.path.join('uploads', uploaded_file.name), ContentFile(uploaded_file.read()))
        file_url = request.build_absolute_uri(default_storage.url(path))
        
        return Response({
            'url': file_url,
            'name': uploaded_file.name,
            'size': uploaded_file.size,
            'type': uploaded_file.content_type
        })

class DashboardMetricsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            now = timezone.now()
            thirty_days_ago = now - timedelta(days=30)
            sixty_days_ago = now - timedelta(days=60)

            user = request.user
            is_super_admin = getattr(user, 'role', '') == 'super_admin'
            profile = getattr(user, 'profile', None)

            # Determine site boundary
            site_id = None
            site = None
            if is_super_admin:
                req_site_id = request.query_params.get('site_id') or request.query_params.get('site')
                if req_site_id:
                    site_id = req_site_id
                    site = Site.objects.filter(id=site_id).first()
            else:
                if profile and profile.site_id:
                    site_id = profile.site_id
                    site = profile.site
                else:
                    # Non-super admin with no site assigned -> zero metrics
                    empty_metrics = {
                        "totalSpend": {"value": 0, "previousValue": 0, "trend": "up"},
                        "budgetUtilization": {"value": 0, "previousValue": 0, "trend": "up"},
                        "openPOs": {"value": 0, "previousValue": 0, "trend": "up"},
                        "pendingApprovals": {"value": 0, "previousValue": 0, "trend": "up"},
                        "inventoryValue": {"value": 0, "previousValue": 0, "trend": "up"},
                        "outstandingPayments": {"value": 0, "previousValue": 0, "trend": "up"},
                        "vendorCompliance": {"value": 0, "previousValue": 0, "trend": "up"},
                        "amcRenewals": {"value": 0, "previousValue": 0, "trend": "up"}
                    }
                    return Response({
                        "dashboardMetrics": empty_metrics,
                        "monthlySpendData": [],
                        "categorySpend": [],
                        "monthly_spend": [],
                        "category_spend": [],
                        "totalSpendDrilldown": [],
                        "bannerStats": {"title": "Campus Procurement", "subtitle": "No site assigned"},
                        "derivedStats": {"totalRevenue": 0, "activeSites": 0, "totalUsers": 0, "totalCompanies": 0},
                        "derivedUpsale": [],
                        "companyWiseSite": [],
                        "moduleWiseSite": [],
                        "derivedModuleRevenue": [],
                        "supportInfo": {"email": "support@citibank.com", "contact": "-", "url": ""}
                    })

            # Base querysets strictly scoped by site
            po_qs = PurchaseOrder.objects.all()
            budget_qs = Budget.objects.all()
            item_qs = Item.objects.all()
            invoice_qs = Invoice.objects.all()

            if site_id:
                po_qs = po_qs.filter(site_id=site_id)
                budget_qs = budget_qs.filter(site_id=site_id)
                item_qs = item_qs.filter(site_id=site_id)
                invoice_qs = invoice_qs.filter(site_id=site_id)

            # 1. Total Spend
            total_spend_val = po_qs.filter(status__in=['approved', 'active', 'completed']).aggregate(value=Sum('net_value'))['value'] or 0.00
            total_spend = float(total_spend_val)

            prev_spend_val = po_qs.filter(
                status__in=['approved', 'active', 'completed'],
                created_at__gte=sixty_days_ago,
                created_at__lt=thirty_days_ago
            ).aggregate(value=Sum('net_value'))['value'] or 0.00
            prev_spend = float(prev_spend_val)

            # 2. Budget Utilization
            budget_agg = budget_qs.aggregate(actual=Sum('actual'), budget=Sum('annual_budget'))
            actual_budget = float(budget_agg['actual'] or 0)
            annual_budget = float(budget_agg['budget'] or 0)
            budget_utilization = round((actual_budget / annual_budget) * 100) if annual_budget > 0 else 0

            # 3. Open POs
            open_pos = po_qs.filter(status__in=['pending', 'pending_procurement_approval', 'approved', 'active', 'budget_hold']).count()
            prev_open_pos = po_qs.filter(
                status__in=['pending', 'pending_procurement_approval', 'approved', 'active', 'budget_hold'],
                created_at__lt=thirty_days_ago
            ).count()

            # 4. Pending Approvals (dynamic RBAC + site scoped check)
            from workflows.models import WorkflowStep
            from workflows.engine import can_user_action_step
            all_pending_steps = WorkflowStep.objects.select_related('instance').filter(status='pending')
            if site_id:
                all_pending_steps = all_pending_steps.filter(instance__site_id=site_id)
            user_pending = [s for s in all_pending_steps if can_user_action_step(request.user, s)]
            pending_approvals = len(user_pending)
            prev_pending_approvals = sum(1 for s in user_pending if s.instance.created_at < thirty_days_ago)

            # 5. Inventory Value
            items = item_qs
            inventory_value = sum(float(i.current_stock) * float(i.unit_price) for i in items)
            prev_inventory_value = inventory_value * 0.98

            # 6. Outstanding Payments
            outstanding_payments_val = invoice_qs.filter(status__in=['pending_approval', 'approved']).aggregate(value=Sum('total_amount'))['value'] or 0.00
            outstanding_payments = float(outstanding_payments_val)
            prev_outstanding = invoice_qs.filter(
                status__in=['pending_approval', 'approved'],
                created_at__lt=thirty_days_ago
            ).aggregate(value=Sum('total_amount'))['value'] or 0.00
            prev_outstanding = float(prev_outstanding)

            # 7. Vendor Compliance
            avg_rating = Vendor.objects.aggregate(value=Avg('sla_rating'))['value'] or 0.00
            vendor_compliance = round(float(avg_rating) * 20)
            prev_rating = Vendor.objects.filter(created_at__lt=thirty_days_ago).aggregate(value=Avg('sla_rating'))['value'] or 0.00
            prev_vendor_compliance = round(float(prev_rating) * 20) or vendor_compliance

            # 8. AMC Renewals
            amc_renewals = RateContract.objects.filter(status='expiring_soon').count()
            prev_amc = RateContract.objects.filter(status='expiring_soon', created_at__lt=thirty_days_ago).count()

            metrics = {
                "totalSpend": {"value": total_spend, "previousValue": prev_spend, "trend": "up" if total_spend >= prev_spend else "down"},
                "budgetUtilization": {"value": budget_utilization, "previousValue": 0, "trend": "up"},
                "openPOs": {"value": open_pos, "previousValue": prev_open_pos, "trend": "up" if open_pos >= prev_open_pos else "down"},
                "pendingApprovals": {"value": pending_approvals, "previousValue": prev_pending_approvals, "trend": "up" if pending_approvals >= prev_pending_approvals else "down"},
                "inventoryValue": {"value": inventory_value, "previousValue": prev_inventory_value, "trend": "up"},
                "outstandingPayments": {"value": outstanding_payments, "previousValue": prev_outstanding, "trend": "up" if outstanding_payments >= prev_outstanding else "down"},
                "vendorCompliance": {"value": vendor_compliance, "previousValue": prev_vendor_compliance, "trend": "up" if vendor_compliance >= prev_vendor_compliance else "down"},
                "amcRenewals": {"value": amc_renewals, "previousValue": prev_amc, "trend": "up" if amc_renewals >= prev_amc else "down"}
            }

            # 9. Monthly Spend Trend (from scoped POs)
            pos = po_qs.filter(status__in=['approved', 'active', 'completed']).order_by('start_date')
            monthly_map = {}
            for p in pos:
                month_str = p.start_date.strftime('%b')
                monthly_map[month_str] = monthly_map.get(month_str, 0) + float(p.net_value)

            monthly_spend_data = [{"month": m, "spend": val} for m, val in monthly_map.items()]
            monthly_spend = [{"month": m, "value": val} for m, val in monthly_map.items()]

            # 10. Category Spend (from scoped POs)
            categories = po_qs.filter(status__in=['approved', 'active', 'completed']).values('category').annotate(value=Sum('net_value')).order_by('-value')
            colors = [
                'hsl(173, 58%, 39%)',
                'hsl(222, 47%, 30%)',
                'hsl(38, 92%, 50%)',
                'hsl(142, 71%, 45%)',
                'hsl(215, 16%, 47%)',
                'hsl(262, 83%, 58%)'
            ]
            category_spend = []
            category_spend_list = []
            for i, c in enumerate(categories):
                category_name = c['category'] or 'Other'
                category_spend.append({
                    "name": category_name,
                    "value": float(c['value'] or 0),
                    "color": colors[i % len(colors)]
                })
                category_spend_list.append({
                    "category": category_name,
                    "value": float(c['value'] or 0)
                })

            # 11. Drilldown Analysis (from scoped POs)
            pos_drill = po_qs.filter(status__in=['approved', 'active', 'completed']).values('tower', 'category', 'vendor_name').annotate(spend=Sum('net_value'))
            towers_map = {}
            for r in pos_drill:
                tower_name = r['tower'] or 'Main Tower'
                cat_name = r['category']
                vendor_name = r['vendor_name']
                amount = float(r['spend'] or 0)

                if tower_name not in towers_map:
                    towers_map[tower_name] = {"id": tower_name.lower().replace(' ', '-'), "label": tower_name, "value": 0, "categories": {}}
                towers_map[tower_name]["value"] += amount

                if cat_name not in towers_map[tower_name]["categories"]:
                    towers_map[tower_name]["categories"][cat_name] = {"id": f"{towers_map[tower_name]['id']}-{cat_name.lower()}", "label": cat_name, "value": 0, "vendors": {}}
                towers_map[tower_name]["categories"][cat_name]["value"] += amount

                if vendor_name not in towers_map[tower_name]["categories"][cat_name]["vendors"]:
                    clean_vendor = re.sub(r'[^a-z0-9]', '', vendor_name.lower())
                    towers_map[tower_name]["categories"][cat_name]["vendors"][vendor_name] = {"id": f"{towers_map[tower_name]['categories'][cat_name]['id']}-{clean_vendor}", "label": vendor_name, "value": 0}
                towers_map[tower_name]["categories"][cat_name]["vendors"][vendor_name]["value"] += amount

            total_spend_drilldown = []
            for t_name, t in towers_map.items():
                children = []
                for c_name, c in t['categories'].items():
                    v_children = [{"id": v['id'], "label": v_name, "value": v['value']} for v_name, v in c['vendors'].items()]
                    children.append({"id": c['id'], "label": c_name, "value": c['value'], "children": v_children})
                total_spend_drilldown.append({"id": t['id'], "label": t_name, "value": t['value'], "children": children})

            # Banner Stats
            org_obj = site.organization if site and hasattr(site, 'organization') else getattr(requester_profile, 'organization', None)
            banner_stats = {
                "title": site.name if site else (org_obj.name if org_obj else "Citi Operations"),
                "subtitle": f"Managed Site • {Vendor.objects.filter(status__iexact='active').count()}+ Active Vendors",
            }
            if site:
                active_projects = getattr(site, 'active_projects', 1)
                banner_stats["subtitle"] = f"{active_projects} Project(s) • {site.city or 'Local'} • {Vendor.objects.filter(status__iexact='active').count()}+ Active Vendors"

            # Dynamic Support info
            support_info = {
                "email": site.site_manager_email if site and site.site_manager_email else "support@citibank.com",
                "contact": site.organization.contact_phone if site and hasattr(site, 'organization') and site.organization and site.organization.contact_phone else "1800-CITI-HELP",
                "url": "https://docs.citibank.com/help"
            }

            # Scoped Organization / Site stats:
            if is_super_admin:
                orgs = Organization.objects.all()
                sites_qs = Site.objects.all()
                users_count = request.user.__class__.objects.filter(is_active=True).count()
                total_rev = sum((float(o.billing_rate) for o in orgs if hasattr(o, 'billing_rate') and o.billing_rate))
            else:
                orgs = Organization.objects.filter(id=profile.organization_id) if profile and profile.organization_id else Organization.objects.none()
                sites_qs = Site.objects.filter(id=site_id)
                users_count = request.user.__class__.objects.filter(profile__site_id=site_id, is_active=True).count()
                total_rev = total_spend

            derived_stats = {
                "totalRevenue": total_rev,
                "activeSites": sites_qs.count(),
                "totalUsers": users_count,
                "totalCompanies": orgs.count(),
            }

            derived_upsale = []
            for org in orgs.order_by('-created_at')[:6]:
                org_sites = sites_qs.filter(organization=org).count()
                derived_upsale.append({
                    "title": org.company_name or org.name,
                    "sites": org_sites or 1,
                    "amount": float(org.billing_rate) if hasattr(org, 'billing_rate') and org.billing_rate else 0.0,
                })

            company_wise_site = []
            for org in orgs[:7]:
                org_sites = sites_qs.filter(organization=org).count()
                company_wise_site.append({
                    "label": org.company_name or org.name,
                    "value": org_sites if org_sites > 0 else 1
                })

            module_map = {}
            for s in sites_qs:
                conf = s.module_configuration
                if isinstance(conf, dict):
                    for k, v in conf.items():
                        if v:
                            module_map[k] = module_map.get(k, 0) + 1

            module_wise_site = [{"label": k.split(':')[-1].title(), "value": v} for k, v in module_map.items()]

            derived_module_revenue = []
            for k, v in module_map.items():
                label = k.split(':')[-1].title()
                derived_module_revenue.append({"title": label, "sites": v, "amount": 0})

            return Response({
                "dashboardMetrics": metrics,
                "monthlySpendData": monthly_spend_data,
                "categorySpend": category_spend,
                "monthly_spend": monthly_spend,
                "category_spend": category_spend_list,
                "totalSpendDrilldown": total_spend_drilldown,
                "bannerStats": banner_stats,
                "derivedStats": derived_stats,
                "derivedUpsale": derived_upsale,
                "companyWiseSite": company_wise_site,
                "moduleWiseSite": module_wise_site,
                "derivedModuleRevenue": derived_module_revenue,
                "supportInfo": support_info
            })
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class GlobalSearchView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        query = request.query_params.get('q', '').strip()
        if len(query) < 2:
            return Response([])

        results = []

        user = request.user
        is_super_admin = getattr(user, 'role', '') == 'super_admin'
        profile = getattr(user, 'profile', None)
        site_id = profile.site_id if (profile and not is_super_admin) else None

        # Search Vendors
        vendors = Vendor.objects.filter(Q(name__icontains=query) | Q(id__icontains=query) | Q(type__icontains=query))[:5]
        for v in vendors:
            results.append({
                "id": v.id,
                "type": "Vendor",
                "title": v.name,
                "subtitle": f"ID: {v.id} | Type: {v.type.title()}",
                "url": f"/masters/vendors"
            })

        # Search Purchase Orders (site-isolated)
        pos = PurchaseOrder.objects.filter(Q(id__icontains=query) | Q(vendor_name__icontains=query))
        if site_id:
            pos = pos.filter(site_id=site_id)
        elif not is_super_admin:
            pos = pos.none()
        for p in pos[:5]:
            results.append({
                "id": p.id,
                "type": "Purchase Order",
                "title": p.id,
                "subtitle": f"Vendor: {p.vendor_name} | {p.status.title()}",
                "url": f"/orders/{p.id}"
            })

        # Search Invoices (site-isolated)
        invoices = Invoice.objects.filter(Q(invoice_number__icontains=query) | Q(vendor_name__icontains=query))
        if site_id:
            invoices = invoices.filter(site_id=site_id)
        elif not is_super_admin:
            invoices = invoices.none()
        for inv in invoices[:5]:
            results.append({
                "id": inv.id,
                "type": "Invoice",
                "title": inv.invoice_number,
                "subtitle": f"PO: {inv.po_id} | Amount: {inv.total_amount}",
                "url": f"/billing/invoices/{inv.id}"
            })

        # Search Indents (site-isolated)
        indents = Indent.objects.filter(Q(id__icontains=query) | Q(category__icontains=query))
        if site_id:
            indents = indents.filter(site_id=site_id)
        elif not is_super_admin:
            indents = indents.none()
        for ind in indents[:5]:
            results.append({
                "id": ind.id,
                "type": "Indent",
                "title": ind.id,
                "subtitle": f"Category: {ind.category} | {ind.status.title()}",
                "url": f"/indents/{ind.id}"
            })
            
        # Search RFQs
        rfqs = RFQ.objects.filter(Q(id__icontains=query) | Q(title__icontains=query) | Q(category__icontains=query))[:5]
        for rfq in rfqs:
            results.append({
                "id": rfq.id,
                "type": "RFQ",
                "title": rfq.title,
                "subtitle": f"RFQ ID: {rfq.id} | {rfq.status.title()}",
                "url": f"/rfqs/{rfq.id}"
            })

        # Search GRNs
        grns = GRN.objects.filter(Q(id__icontains=query) | Q(vendor_name__icontains=query) | Q(po_id__icontains=query))[:5]
        for grn in grns:
            results.append({
                "id": grn.id,
                "type": "GRN",
                "title": grn.id,
                "subtitle": f"Vendor: {grn.vendor_name} | PO: {grn.po_id}",
                "url": f"/grns/{grn.id}"
            })

        return Response(results)

class NotificationViewSet(ModelViewSet):
    serializer_class = NotificationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Notification.objects.filter(user=self.request.user)
    
    @action(detail=True, methods=['post'])
    def mark_read(self, request, pk=None):
        notif = self.get_object()
        notif.is_read = True
        notif.save()
        return Response({'status': 'read'})

    @action(detail=False, methods=['post'])
    def mark_all_read(self, request):
        self.get_queryset().update(is_read=True)
        return Response({'status': 'all_read'})

class AIAssistantView(APIView):
    permission_classes = [IsAuthenticated]
    def post(self, request):
        user_message = request.data.get('message', '')
        if not user_message:
            return Response({'error': 'Message is required'}, status=400)

        msg_lower = user_message.lower()
        # 1. Reject any action verbs
        action_keywords = ['create', 'make', 'update', 'delete', 'approve', 'reject', 'add', 'remove']
        if any(keyword in msg_lower for keyword in action_keywords):
            return Response({'response': 'This feature is coming soon.'})

        # 2. Local Database Scanner (ZERO TOKENS)
        indents_total = Indent.objects.count()
        indents_pending = Indent.objects.filter(status='pending').count()
        pos_total = PurchaseOrder.objects.count()
        pos_pending = PurchaseOrder.objects.filter(status='pending').count()
        rfqs_total = RFQ.objects.count()
        invoices_total = Invoice.objects.count()
        vendors_total = Vendor.objects.count()

        if 'pending' in msg_lower or 'approval' in msg_lower:
            reply = f"Scanning Database... Found **{indents_pending} Indents** and **{pos_pending} Purchase Orders** currently pending approval."
            return Response({'response': reply})
            
        elif 'how many' in msg_lower or 'count' in msg_lower or 'total' in msg_lower:
            reply = f"Scanning Database... Here are the total records:\n- **Indents**: {indents_total}\n- **Purchase Orders**: {pos_total}\n- **RFQs**: {rfqs_total}\n- **Invoices**: {invoices_total}\n- **Vendors**: {vendors_total}"
            return Response({'response': reply})
            
        elif any(keyword in msg_lower for keyword in ['indent', 'po', 'purchase', 'order', 'rfq', 'invoice', 'vendor', 'spend', 'budget']):
            reply = f"Database Snapshot:\n- Indents (Pending/Total): {indents_pending}/{indents_total}\n- POs (Pending/Total): {pos_pending}/{pos_total}\n- Vendors: {vendors_total}"
            return Response({'response': reply})
            
        else:
            return Response({'response': 'This feature is coming soon.'})
