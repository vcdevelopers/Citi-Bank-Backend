import logging
from django.utils import timezone
from django.db import transaction
from django.apps import apps
from django.contrib.auth import get_user_model
from .models import WorkflowInstance, WorkflowStep

logger = logging.getLogger(__name__)
User = get_user_model()

# Central registry mapping workflow module keys to Django model references
MODULE_MODELS = {
    'indents': 'procurement.Indent',
    'orders': 'procurement.PurchaseOrder',
    'invoices': 'procurement.Invoice',
    'expenses': 'procurement.Expense',
    'payments': 'procurement.PaymentProposal',
    'rfqs': 'procurement.RFQ',
    'budgets': 'procurement.Budget',
    'grns': 'inventory.GRN',
    'inspections': 'inventory.ProductInspection',
}

# Mapping from workflow module keys to RBAC feature keys
MODULE_FEATURE_KEYS = {
    'indents': 'procurement:indents',
    'orders': 'procurement:orders',
    'invoices': 'procurement:billing',
    'expenses': 'procurement:expenses',
    'payments': 'procurement:payments',
    'rfqs': 'procurement:rfqs',
    'budgets': 'procurement:budgets',
    'grns': 'procurement:grn',
    'inspections': 'procurement:qc',
}


def get_user_role_name(user):
    """Resolve the effective RBAC role name for a user."""
    profile = getattr(user, 'profile', None)
    if profile and getattr(profile, 'role', None):
        return profile.role.role_name
    return getattr(user, 'role', '')


def user_has_module_approve_permission(user, module_key, required_permission=None):
    """Check RBAC RoleAccessMapping / RoleModulePermission for approval authority."""
    user_role = get_user_role_name(user)
    if user_role == 'super_admin' or getattr(user, 'role', '') == 'super_admin':
        return True

    feature_key = required_permission or MODULE_FEATURE_KEYS.get(module_key, f'procurement:{module_key}')
    try:
        from access_control.models import Role, RoleModulePermission
        from setups.models import RoleAccessMapping

        profile = getattr(user, 'profile', None)
        role_obj = getattr(profile, 'role', None) if profile else None
        if not role_obj:
            role_obj = Role.objects.filter(role_name=user_role, status='Active').first()
        if not role_obj or role_obj.status != 'Active':
            return False

        dept = getattr(profile, 'department', None) if profile else None
        mapping = None
        if dept:
            mapping = RoleAccessMapping.objects.filter(role=role_obj, department=dept).first()
        if not mapping:
            mapping = RoleAccessMapping.objects.filter(role=role_obj, department=None).first()

        if mapping and mapping.permissions:
            feat_perms = mapping.permissions.get(feature_key, {})
            if feat_perms.get('approve'):
                return True

        return RoleModulePermission.objects.filter(
            role=role_obj, module_key=feature_key, can_approve=True
        ).exists()
    except Exception as e:
        logger.error(f"RBAC permission check error: {e}")
        return False


def can_user_action_step(user, step, doc=None):
    """
    Dynamically validate whether `user` is authorized to action `step`
    based on RBAC roles, permissions, and reporting hierarchy.
    """
    user_role = get_user_role_name(user)
    raw_role = getattr(user, 'role', '')
    if user_role == 'super_admin' or raw_role == 'super_admin':
        return True

    # STRICT SITE BOUNDARY: User's site must match step instance's site
    if user_role != 'super_admin' and raw_role != 'super_admin':
        instance = getattr(step, 'instance', None)
        instance_site_id = getattr(instance, 'site_id', None) if instance else None
        user_profile = getattr(user, 'profile', None)
        user_site_id = getattr(user_profile, 'site_id', None) if user_profile else None
        if instance_site_id and user_site_id and instance_site_id != user_site_id:
            return False
        if instance_site_id and not user_site_id:
            return False

    assignment_type = getattr(step, 'assignment_type', 'role') or 'role'

    if assignment_type == 'reporting_manager':
        return step.assigned_user_id is not None and str(step.assigned_user_id) == str(user.id)

    if assignment_type == 'permission':
        return user_has_module_approve_permission(
            user, step.instance.module, getattr(step, 'required_permission', None)
        )

    # Default: role-based assignment (also allow explicit assigned_user match)
    if step.assigned_user_id and str(step.assigned_user_id) == str(user.id):
        return True

    user_role_lower = user_role.lower().strip()
    raw_role_lower = raw_role.lower().strip()
    assigned_lower = step.assigned_role_name.lower().strip()
    role_matches = (
        user_role_lower == assigned_lower
        or raw_role_lower == assigned_lower
        or user_role_lower.replace(' ', '_').replace('-', '_') == assigned_lower.replace(' ', '_').replace('-', '_')
        or raw_role_lower.replace(' ', '_').replace('-', '_') == assigned_lower.replace(' ', '_').replace('-', '_')
    )
    if not role_matches:
        # Dynamic RBAC fallback: allow user if they have approval permission on the module within the site
        module_name = getattr(step.instance, 'module', None)
        if module_name and user_has_module_approve_permission(user, module_name):
            return True
        if user_role in ('admin', 'client_admin'):
            return True
        return False

    # Verify Role is active if present in access_control.Role
    try:
        from access_control.models import Role
        role_obj = Role.objects.filter(role_name=step.assigned_role_name).first()
        if role_obj and role_obj.status != 'Active':
            return False
    except Exception:
        pass

    return True

def get_model_class(module_key):
    model_path = MODULE_MODELS.get(module_key)
    if not model_path:
        raise ValueError(f"Unknown workflow module key: {module_key}")
    return apps.get_model(model_path)

def get_document(module_key, entity_id):
    model_class = get_model_class(module_key)
    return model_class.objects.get(id=entity_id)

def check_budget_utilisation(doc):
    try:
        from decimal import Decimal
        Budget = apps.get_model('procurement.Budget')
        category = getattr(doc, 'category', '')
        tower = getattr(doc, 'tower', '')
        dept = getattr(doc, 'department', '')
        v = getattr(doc, 'net_value', None)
        if v is None: v = getattr(doc, 'total_amount', None)
        if v is None: v = getattr(doc, 'total_value', None)
        if v is None: v = getattr(doc, 'estimated_value', None)
        if v is None: v = getattr(doc, 'estimated_cost', Decimal('0.00'))
        val = Decimal(str(v))
        
        budget = Budget.objects.filter(category__iexact=category, tower__iexact=tower).first()
        if not budget and dept:
            budget = Budget.objects.filter(department__iexact=dept).first()
        if not budget:
            budget = Budget.objects.filter(category__iexact=category).first()

        if budget:
            spent_or_committed = Decimal(str(budget.committed)) + Decimal(str(budget.actual))
            budget_limit = Decimal(str(budget.allocated)) if Decimal(str(budget.allocated)) > 0 else Decimal(str(budget.annual_budget))
            available = budget_limit - spent_or_committed
            utilization_pct = ((spent_or_committed + val) / budget_limit) * Decimal('100')
            
            if val > available:
                return False, f"Overspend Alert: Net value (₹{val:,.2f}) exceeds available budget (₹{available:,.2f}). Current utilization is at {utilization_pct:.1f}%.", float(utilization_pct), True
            
            if utilization_pct >= Decimal('90.0'):
                return True, f"Warning: Budget utilization is high ({utilization_pct:.1f}%). Remaining balance: ₹{available - val:,.2f}", float(utilization_pct), True
                
            return True, f"Budget verified. Utilization will be {utilization_pct:.1f}%. Remaining: ₹{available - val:,.2f}", float(utilization_pct), False
            
        return True, "No budget restriction defined.", 0.0, False
    except Exception as e:
        return True, f"Budget check bypassed: {str(e)}", 0.0, False

def update_budget_consumption(doc, action):
    try:
        from decimal import Decimal
        Budget = apps.get_model('procurement.Budget')
        category = getattr(doc, 'category', '')
        tower = getattr(doc, 'tower', '')
        v = getattr(doc, 'net_value', None)
        if v is None: v = getattr(doc, 'total_value', None)
        if v is None: v = getattr(doc, 'estimated_cost', None)
        if v is None: v = getattr(doc, 'total_amount', Decimal('0.00'))
        val = Decimal(str(v))
        
        budget = Budget.objects.filter(category__iexact=category, tower__iexact=tower).first()
        if not budget:
            budget = Budget.objects.filter(category__iexact=category).first()
            
        if budget:
            if action == 'commit':
                budget.committed = Decimal(str(budget.committed)) + val
            elif action == 'release':
                budget.committed = max(Decimal('0.00'), Decimal(str(budget.committed)) - val)
            elif action == 'actualize':
                budget.committed = max(Decimal('0.00'), Decimal(str(budget.committed)) - val)
                budget.actual = Decimal(str(budget.actual)) + val
            budget.save()
    except Exception as e:
        logger.error(f"Failed to update budget consumption: {str(e)}")
        raise e

@transaction.atomic
def initialize_workflow(module_key, entity_id, created_by_user):
    """
    Submits a document to the workflow engine, initializes steps, and updates fields.
    """
    doc = get_document(module_key, entity_id)
    doc.created_by = created_by_user.email
    prev_status = doc.status

    if module_key == 'indents':
        from rest_framework.exceptions import ValidationError
        from decimal import Decimal
        is_valid, msg, util_pct, is_overspent = check_budget_utilisation(doc)
        if is_overspent and not is_valid:
            Budget = apps.get_model('procurement.Budget')
            category = getattr(doc, 'category', '')
            tower = getattr(doc, 'tower', '')
            dept = getattr(doc, 'department', '')
            val = Decimal(str(getattr(doc, 'estimated_cost', Decimal('0.00'))))
            
            budget = Budget.objects.filter(category__iexact=category, tower__iexact=tower).first()
            if not budget and dept:
                budget = Budget.objects.filter(department__iexact=dept).first()
            if not budget:
                budget = Budget.objects.filter(category__iexact=category).first()
                
            if budget:
                spent_or_committed = Decimal(str(budget.committed)) + Decimal(str(budget.actual))
                budget_limit = Decimal(str(budget.allocated)) if Decimal(str(budget.allocated)) > 0 else Decimal(str(budget.annual_budget))
                available = budget_limit - spent_or_committed
                shortfall = val - available
                
                err_msg = (
                    f"Insufficient budget for this requisition.\n"
                    f"Available Budget: ₹{available:,.2f}\n"
                    f"Requested Amount: ₹{val:,.2f}\n"
                    f"Shortfall: ₹{shortfall:,.2f}"
                )
                raise ValidationError(err_msg)
    
    doc.approval_level = 1

    # Determine document site and creator profile
    creator_profile = getattr(created_by_user, 'profile', None)
    doc_site = getattr(doc, 'site', None)
    doc_site_id = getattr(doc, 'site_id', None) or (doc_site.id if doc_site else None)
    if not doc_site_id and creator_profile:
        doc_site_id = getattr(creator_profile, 'site_id', None)
    if doc_site_id and not doc_site:
        try:
            from organizations.models import Site
            doc_site = Site.objects.filter(id=doc_site_id).first()
        except Exception:
            pass

    if doc_site and not getattr(doc, 'site_id', None) and hasattr(doc, 'site'):
        try:
            doc.site = doc_site
            doc.save(update_fields=['site'])
        except Exception:
            pass

    # Check for existing workflow instance
    instance, created = WorkflowInstance.objects.update_or_create(
        module=module_key,
        entity_id=str(entity_id),
        defaults={'status': 'pending', 'site': doc_site}
    )

    # Clean old steps
    WorkflowStep.objects.filter(instance=instance).delete()

    # Fetch dynamic workflow rules from the database
    from .models import WorkflowRule
    from decimal import Decimal
    from rest_framework.exceptions import ValidationError
    from django.db.models import Q

    # Helper to determine document value
    def get_document_amount(document):
        v = getattr(document, 'net_value', None)
        if v is None: v = getattr(document, 'total_value', None)
        if v is None: v = getattr(document, 'estimated_cost', None)
        if v is None: v = getattr(document, 'total_amount', Decimal('0.00'))
        return Decimal(str(v)) if v else Decimal('0.00')

    doc_amount = get_document_amount(doc)
    doc_type = (getattr(doc, 'type', None) or getattr(doc, 'budget_type', None) or '').lower()

    # Scope workflow rules strictly to document/creator site
    db_rules = WorkflowRule.objects.filter(module=module_key)
    if doc_site_id:
        site_rules = db_rules.filter(site_id=doc_site_id)
        if site_rules.exists():
            db_rules = site_rules
        else:
            db_rules = db_rules.filter(site__isnull=True)
    else:
        db_rules = db_rules.filter(site__isnull=True)

    db_rules = db_rules.order_by('step_sequence', 'id')

    # Check if department-specific workflow rules exist for the creator's department
    creator_dept_id = getattr(creator_profile, 'department_id', None) if creator_profile else None
    if creator_dept_id:
        dept_rules = db_rules.filter(department_id=creator_dept_id)
        if dept_rules.exists():
            db_rules = dept_rules
        else:
            db_rules = db_rules.filter(department_id__isnull=True)
    else:
        dept_free_rules = db_rules.filter(department_id__isnull=True)
        if dept_free_rules.exists():
            db_rules = dept_free_rules

    if not db_rules.exists():
        raise ValidationError(f"No workflow configured for {module_key}. Please contact the administrator.")

    filtered_rules = []
    for rule in db_rules:
        if not (Decimal(str(rule.min_amount)) <= doc_amount <= Decimal(str(rule.max_amount))):
            continue
        cond = (getattr(rule, 'conditional_type', 'always') or 'always').lower()
        if cond == 'capex_only' and doc_type != 'capex':
            continue
        if cond == 'opex_only' and doc_type != 'opex':
            continue
        filtered_rules.append(rule)

    if not filtered_rules:
        raise ValidationError(f"No workflow configured for document amount ₹{doc_amount:,.2f} in {module_key}. Please contact the administrator.")

    # Normalize step_sequence while preserving parallel rules sharing the same rule.step_sequence
    unique_seqs = sorted({r.step_sequence for r in filtered_rules})
    seq_map = {orig_seq: idx + 1 for idx, orig_seq in enumerate(unique_seqs)}

    steps_to_create = []
    for rule in filtered_rules:
        norm_seq = seq_map[rule.step_sequence]
        due = timezone.now() + timezone.timedelta(hours=rule.sla_hours)
        assignment_type = getattr(rule, 'assignment_type', 'role') or 'role'
        execution_type = getattr(rule, 'execution_type', 'sequential') or 'sequential'
        required_perm = getattr(rule, 'required_permission', None)
        stage_name = getattr(rule, 'stage_name', None) or (
            'Reporting Manager' if assignment_type == 'reporting_manager'
            else rule.required_role_name.replace('_', ' ').title()
        )
        raw_slug = getattr(rule, 'stage_slug', None) or rule.required_role_name or stage_name
        stage_slug = raw_slug.strip().lower().replace(' ', '_').replace('-', '_')

        assigned_user = None
        assigned_role_name = rule.required_role_name or 'approver'

        if assignment_type == 'reporting_manager':
            mgr = getattr(creator_profile, 'reporting_manager', None) if creator_profile else None
            if mgr and mgr.is_active:
                assigned_user = mgr
                assigned_role_name = get_user_role_name(mgr) or 'reporting_manager'
            else:
                # Fallback to role within site first
                if doc_site_id:
                    assigned_user = User.objects.filter(
                        is_active=True, profile__site_id=doc_site_id
                    ).filter(
                        Q(role__iexact=assigned_role_name) | Q(profile__role__role_name__iexact=assigned_role_name)
                    ).first()
                if not assigned_user:
                    assigned_user = User.objects.filter(
                        is_active=True
                    ).filter(
                        Q(role__iexact=assigned_role_name) | Q(profile__role__role_name__iexact=assigned_role_name)
                    ).first()
        elif assignment_type == 'permission':
            # Find an active user whose RBAC role grants approval permission
            candidates = User.objects.filter(is_active=True).select_related('profile__role')
            if doc_site_id:
                candidates = candidates.filter(profile__site_id=doc_site_id)
            for candidate in candidates:
                if user_has_module_approve_permission(candidate, module_key, required_perm):
                    assigned_user = candidate
                    assigned_role_name = get_user_role_name(candidate) or assigned_role_name
                    break
        else:
            if assigned_role_name == 'vendor' and module_key == 'orders':
                vendor_id = getattr(doc, 'vendor', None)
                if vendor_id:
                    try:
                        from vendors.models import Vendor
                        vendor_obj = Vendor.objects.filter(id=vendor_id).first()
                        if vendor_obj and vendor_obj.email:
                            assigned_user = User.objects.filter(email=vendor_obj.email).first()
                    except Exception as e:
                        logger.error(f"Failed to lookup vendor user: {e}")

            if not assigned_user and doc_site_id:
                # First check within document's site
                site_users = User.objects.filter(is_active=True, profile__site_id=doc_site_id).select_related('profile__role')
                doc_dept = getattr(doc, 'department', None)
                if doc_dept:
                    assigned_user = site_users.filter(
                        Q(role__iexact=assigned_role_name) | Q(profile__role__role_name__iexact=assigned_role_name),
                        department__iexact=doc_dept
                    ).first()
                if not assigned_user:
                    assigned_user = site_users.filter(
                        Q(role__iexact=assigned_role_name) | Q(profile__role__role_name__iexact=assigned_role_name)
                    ).first()
                if not assigned_user:
                    for candidate in site_users:
                        if user_has_module_approve_permission(candidate, module_key):
                            assigned_user = candidate
                            break

            if not assigned_user:
                # Global fallback if no site-specific user found
                doc_dept = getattr(doc, 'department', None)
                if doc_dept:
                    assigned_user = User.objects.filter(
                        is_active=True, department__iexact=doc_dept
                    ).filter(
                        Q(role__iexact=assigned_role_name) | Q(profile__role__role_name__iexact=assigned_role_name)
                    ).first()
                if not assigned_user:
                    assigned_user = User.objects.filter(
                        is_active=True
                    ).filter(
                        Q(role__iexact=assigned_role_name) | Q(profile__role__role_name__iexact=assigned_role_name)
                    ).first()

        if not assigned_user:
            logger.warning(f"No user configured for role/assignment '{assigned_role_name}' in workflow {module_key}")

        step = WorkflowStep(
            instance=instance,
            step_sequence=norm_seq,
            assigned_role_name=assigned_role_name,
            stage_name=stage_name,
            stage_slug=stage_slug,
            assignment_type=assignment_type,
            required_permission=required_perm,
            execution_type=execution_type,
            parallel_group=getattr(rule, 'parallel_group', None),
            assigned_user=assigned_user,
            status='pending' if norm_seq == 1 else 'queued',
            sla_hours=rule.sla_hours,
            due_at=due
        )
        steps_to_create.append(step)

    WorkflowStep.objects.bulk_create(steps_to_create)

    # Set document routing state dynamically from first pending step(s)
    first_steps = list(WorkflowStep.objects.filter(instance=instance, step_sequence=1))
    if first_steps:
        first_step = first_steps[0]
        second_step = WorkflowStep.objects.filter(instance=instance, step_sequence=2).first()
        doc.current_approver = ', '.join([s.assigned_role_name for s in first_steps])
        doc.next_role = second_step.assigned_role_name if second_step else 'None'
        first_slug = (first_step.stage_slug or first_step.assigned_role_name or 'approval').strip().lower().replace(' ', '_').replace('-', '_')
        doc.status = f"pending_{first_slug}" if first_slug and first_slug != 'None' else 'pending_approval'
    else:
        doc.current_approver = 'None'
        doc.next_role = 'None'
        doc.status = 'approved'

    doc.workflow_history = [{
        'user': created_by_user.email,
        'action': 'Submitted',
        'comments': 'Submitted for approval.',
        'timestamp': timezone.now().isoformat()
    }]
    if module_key == 'orders':
        if doc.status in ('approved', 'closed', 'vendor_accepted') and prev_status not in ('approved', 'closed', 'vendor_accepted'):
            update_budget_consumption(doc, 'commit')
    doc.save()

    for fs in first_steps:
        try:
            trigger_next_approver_email(fs, doc)
        except Exception as e:
            logger.error(f"Failed to trigger initial approver email: {e}")

    return doc

@transaction.atomic
def action_workflow_step(step_id, action_type, user, comments='', justification='', recommended_vendor='', decision=''):
    """
    Process an approval, rejection, hold or send back.
    """
    if action_type not in ('approve', 'reject', 'hold', 'send_back'):
        raise ValueError("Action must be 'approve', 'reject', 'hold', or 'send_back'")

    step = WorkflowStep.objects.select_related('instance').get(id=step_id)
    instance = step.instance
    doc = get_document(instance.module, instance.entity_id)
    prev_status = doc.status

    # Validate roles, RBAC permissions, and reporting hierarchy dynamically
    if not can_user_action_step(user, step, doc):
        required_role = step.assigned_role_name
        user_role = get_user_role_name(user)
        raise PermissionError(
            f"Action requires role/permission '{required_role}' "
            f"(Current user role: '{user_role}', email: '{user.email}')"
        )

    if action_type == 'hold':
        step.status = 'escalated'
        step.comments = f"[HOLD] {comments}"
    elif action_type == 'send_back':
        step.status = 'rejected'
        step.comments = f"[SEND BACK] {comments}"
    else:
        step.status = 'approved' if action_type == 'approve' else 'rejected'
        step.comments = comments
        
    step.actioned_at = timezone.now()
    step.actioned_by = user
    step.save()

    # Update corresponding ApprovalRequest if it exists
    try:
        from approvals.models import ApprovalRequest
        module_to_entity = {
            'indents': 'indent',
            'orders': 'purchase_order',
            'invoices': 'invoice',
            'expenses': 'expense',
            'payments': 'payment',
        }
        entity_type = module_to_entity.get(instance.module)
        if entity_type:
            ar = ApprovalRequest.objects.filter(
                entity_type=entity_type,
                entity_id=str(instance.entity_id),
                status='pending'
            ).first()
            if ar:
                ar.status = 'approved' if action_type == 'approve' else 'rejected'
                ar.remarks = comments
                ar.save()
    except Exception as e:
        logger.error(f"Failed to update corresponding ApprovalRequest: {e}")


    history_entry = {
        'user': user.email,
        'user_name': user.name if hasattr(user, 'name') else user.username,
        'user_id': str(user.id),
        'role': user.role,
        'action': action_type.capitalize() if action_type != 'send_back' else 'Send Back',
        'decision': decision or (action_type.capitalize() if action_type != 'send_back' else 'Send Back'),
        'recommended_vendor': recommended_vendor or getattr(doc, 'recommended_vendor_id', ''),
        'comments': comments,
        'remarks': comments,
        'justification': justification,
        'timestamp': timezone.now().isoformat()
    }
    
    if not doc.workflow_history:
        doc.workflow_history = []
    doc.workflow_history.append(history_entry)

    if action_type == 'send_back':
        # Return workflow to previous stage dynamically based on sequence
        prev_seq = step.step_sequence - 1
        prev_step = WorkflowStep.objects.filter(instance=instance, step_sequence=prev_seq).first()
        if prev_step:
            prev_step.status = 'pending'
            prev_step.actioned_at = None
            prev_step.actioned_by = None
            prev_step.comments = None
            prev_step.save()
            try:
                trigger_next_approver_email(prev_step, doc)
            except Exception:
                pass
            
            doc.approval_level = prev_seq
            doc.current_approver = prev_step.assigned_role_name
            doc.status = f"pending_{prev_step.assigned_role_name}"
        
        WorkflowStep.objects.filter(instance=instance, step_sequence__gte=step.step_sequence).update(
            status='queued', actioned_at=None, actioned_by=None, comments=None
        )
        doc.save()
        return doc

    if action_type == 'reject':
        if not comments or not comments.strip():
            raise ValueError("Rejection reason is required before submitting the rejection.")

        doc.status = 'REJECTED' if instance.module == 'rfqs' else 'rejected'
        doc.rejection_reason = comments
        doc.rejected_by = user.email
        doc.rejected_at = timezone.now()
        doc.current_approver = None
        doc.next_role = None
        doc.save()

        instance.status = 'REJECTED' if instance.module == 'rfqs' else 'rejected'
        instance.save()
        
        try:
            from core.models import Notification
            Notification.objects.create(
                user=instance.created_by,
                title=f"{instance.module.upper()} Rejected",
                message=f"Your {instance.module} document ({doc.id}) was rejected by {user.email}. Reason: {comments}",
                link_url=f"/dashboard"
            )
        except Exception as e:
            logger.error(f"Failed to create rejection notification: {e}")

        if instance.module == 'orders':
            if prev_status in ('approved', 'closed', 'vendor_accepted'):
                update_budget_consumption(doc, 'release')

        if instance.module == 'invoices':
            try:
                from utils.email_helper import send_invoice_rejection_email
                from vendors.models import Vendor
                vendor = Vendor.objects.filter(id=doc.vendor_id).first()
                vendor_email = vendor.email if (vendor and vendor.email) else 'vendor@example.com'
                send_invoice_rejection_email(
                    vendor_email=vendor_email,
                    vendor_name=doc.vendor_name,
                    invoice_number=doc.invoice_number,
                    reason=comments
                )
            except Exception as email_err:
                logger.error(f"Failed to send invoice rejection email: {str(email_err)}")

            try:
                from vendors.models import AuditLog
                AuditLog.objects.create(
                    action='INVOICE_REJECTED',
                    target_type='INVOICE',
                    target_id=str(doc.id),
                    actioned_by=user.email,
                    comments=f"Invoice {doc.invoice_number} rejected. Reason: {comments}"
                )
            except Exception as audit_err:
                logger.error(f"Failed to log rejection audit trail: {str(audit_err)}")

        if instance.module == 'payments':
            try:
                from vendors.models import Vendor
                vendor = Vendor.objects.filter(id=doc.vendor_id).first()
                vendor_email = vendor.email if (vendor and vendor.email) else 'vendor@example.com'
                from django.core.mail import send_mail
                from django.utils.html import strip_tags
                from utils.email_helper import get_email_base_html
                title = f"Payment Proposal Cancelled - Reference: {doc.id}"
                content_html = f"""
                <p>Dear Partner,</p>
                <p>We regret to inform you that the payment proposal <strong>{doc.id}</strong> has been cancelled/rejected during our internal review.</p>
                <div style="background-color:#F3F4F6;border:1px solid #E5E7EB;border-radius:6px;padding:15px;margin:20px 0;">
                  <p style="margin:0 0 6px 0;"><strong>Proposal Reference:</strong> {doc.id}</p>
                  <p style="margin:0 0 6px 0;"><strong>Net Amount:</strong> ₹{float(doc.net_payable):,.2f}</p>
                  <p style="margin:0;"><strong>Reason:</strong> {comments}</p>
                </div>
                <p>If you have any questions, please contact the finance team.</p>
                """
                html_message = get_email_base_html(title, content_html)
                plain_message = strip_tags(html_message)
                send_mail(
                    subject=title,
                    message=plain_message,
                    from_email='noreply.procurementdemo@gmail.com',
                    recipient_list=[vendor_email],
                    html_message=html_message,
                    fail_silently=False
                )
            except Exception as email_err:
                logger.error(f"Failed to send payment proposal cancellation email: {str(email_err)}")

        WorkflowStep.objects.filter(instance=instance, status='pending').update(status='cancelled')
        return doc

    # Generic Parallel Stage Completion Check:
    # If there are other pending steps at the same step_sequence, wait for them before advancing.
    sibling_pending = WorkflowStep.objects.filter(
        instance=instance,
        step_sequence=step.step_sequence,
        status='pending'
    ).exclude(id=step.id)

    if sibling_pending.exists():
        remaining_roles = [s.assigned_role_name for s in sibling_pending]
        slug = step.stage_slug or step.assigned_role_name
        doc.status = f"waiting_parallel_{slug}"
        doc.current_approver = ', '.join(remaining_roles)
        next_after = WorkflowStep.objects.filter(
            instance=instance,
            step_sequence__gt=step.step_sequence
        ).order_by('step_sequence').first()
        doc.next_role = next_after.assigned_role_name if next_after else 'None'
        doc.save()
        return doc

    # Advance to next sequence level (supports both sequential single step and parallel multi-step)
    next_steps = list(WorkflowStep.objects.filter(
        instance=instance,
        step_sequence__gt=step.step_sequence,
        status='queued'
    ).order_by('step_sequence'))

    if next_steps:
        next_seq = next_steps[0].step_sequence
        active_next_steps = [s for s in next_steps if s.step_sequence == next_seq]

        for ns in active_next_steps:
            ns.status = 'pending'
            ns.due_at = timezone.now() + timezone.timedelta(hours=ns.sla_hours)
            ns.save()

        primary_next = active_next_steps[0]
        doc.approval_level = next_seq
        doc.current_approver = ', '.join([s.assigned_role_name for s in active_next_steps])

        if len(active_next_steps) > 1:
            slug = primary_next.stage_slug or f"stage_{next_seq}"
            doc.status = f"pending_parallel_{slug}"
        elif instance.module == 'orders' and primary_next.assigned_role_name == 'vendor':
            doc.status = 'approved'
        else:
            slug = primary_next.stage_slug or primary_next.assigned_role_name
            doc.status = f"pending_{slug}"

        future_step = WorkflowStep.objects.filter(
            instance=instance,
            step_sequence__gt=next_seq
        ).order_by('step_sequence').first()
        doc.next_role = future_step.assigned_role_name if future_step else 'None'
        doc.save()

        for ns in active_next_steps:
            try:
                trigger_next_approver_email(ns, doc)
            except Exception as e:
                logger.error(f"Failed to trigger next approver email: {e}")
    else:
        if instance.module == 'rfqs':
            doc.status = 'AWARD_READY'
        else:
            doc.status = 'approved'
            if instance.module == 'invoices':
                update_budget_consumption(doc, 'actualize')

        # Collect all approvers across steps for audit summary
        all_approved_emails = [
            s.actioned_by.email for s in WorkflowStep.objects.filter(
                instance=instance, status='approved'
            ).select_related('actioned_by') if s.actioned_by
        ]
        doc.current_approver = None
        doc.next_role = None
        doc.approved_by = ', '.join(dict.fromkeys(all_approved_emails)) or user.email
        doc.approved_at = timezone.now()
        if instance.module == 'orders':
            if doc.status in ('approved', 'closed', 'vendor_accepted') and prev_status not in ('approved', 'closed', 'vendor_accepted'):
                update_budget_consumption(doc, 'commit')
        doc.save()

        instance.status = 'approved'
        instance.save()
        
        try:
            from core.models import Notification
            Notification.objects.create(
                user=instance.created_by,
                title=f"{instance.module.upper()} Approved",
                message=f"Your {instance.module} document ({doc.id}) has been fully approved.",
                link_url=f"/dashboard"
            )
        except Exception as e:
            logger.error(f"Failed to create final approval notification: {e}")
        
        # Send PO email to vendor upon final approval
        if instance.module == 'orders':
            try:
                from utils.email_helper import send_po_creation_email
                send_po_creation_email(doc)
            except Exception as e:
                logger.error(f"Failed to send PO creation email after approval: {e}")

    return doc


def trigger_next_approver_email(step, doc):
    try:
        from utils.email_helper import send_workflow_approval_email
        from django.conf import settings
        
        user = step.assigned_user
        if not user:
            from django.contrib.auth import get_user_model
            User = get_user_model()
            user = User.objects.filter(role=step.assigned_role_name, is_active=True).first()
            
        if not user:
            logger.warning(f"No user found for role {step.assigned_role_name} to send workflow email.")
            return
            
        module_name = step.instance.module
        document_id = doc.id
        title = f"{module_name[:-1].upper() if module_name.endswith('s') else module_name.upper()} Approval Required"
        
        # Build portal link dynamically and attach one-click email approval token
        from utils.email_helper import get_document_link
        portal_link = get_document_link(module_name, document_id)

        from rest_framework_simplejwt.tokens import AccessToken
        from datetime import timedelta
        token = AccessToken()
        token["user_id"] = str(user.id)
        token["role"] = get_user_role_name(user)
        token["approval_role"] = step.assigned_role_name
        token["module"] = module_name
        token["document_id"] = str(doc.id)
        token["approval_link"] = True
        token["purpose"] = "email_approval"

        token_lifetime_secs = getattr(settings, 'EMAIL_APPROVAL_TOKEN_LIFETIME_SECONDS', 3600)
        token.set_exp(lifetime=timedelta(seconds=token_lifetime_secs))

        sep = '&' if '?' in portal_link else '?'
        portal_link = f"{portal_link}{sep}token={str(token)}"
        # Direct relative path for in-app navigation
        mod_norm = module_name.lower().replace('-', '_').rstrip('s')
        if mod_norm in ('payment_proposal', 'payment_proposals', 'payment'):
            notif_link = f"/payments/proposals/{document_id}"
        elif mod_norm in ('invoice', 'invoices', 'billing'):
            notif_link = f"/billing/invoices/{document_id}"
        elif mod_norm in ('rfq', 'rfqs'):
            notif_link = f"/rfqs/{document_id}"
        elif mod_norm in ('purchase_order', 'purchase_orders', 'order'):
            notif_link = f"/orders/{document_id}"
        elif mod_norm in ('grn', 'grns'):
            notif_link = f"/grns/{document_id}"
        elif mod_norm in ('indent', 'indents', 'requisition'):
            notif_link = f"/indents/{document_id}"
        else:
            notif_link = "/dashboard"

        try:
            from core.models import Notification
            Notification.objects.create(
                user=user,
                title=title,
                message=f"A {module_name} document ({document_id}) requires your approval.",
                link_url=notif_link
            )
        except Exception as e:
            logger.error(f"Failed to create real-time notification: {e}")

        # Extract vendor and amount
        vendor_name = getattr(doc, 'vendor_name', None)
        amount = getattr(doc, 'estimated_cost', 
                         getattr(doc, 'net_value', 
                         getattr(doc, 'total_amount', 
                         getattr(doc, 'amount', None))))
                         
        created_by = getattr(doc, 'created_by', '')
        display_stage = getattr(step, 'stage_name', None) or step.assigned_role_name.replace('_', ' ').title()
        stage_name = f"Level {step.step_sequence} - {display_stage}"
        
        send_workflow_approval_email(
            user=user,
            module_name=module_name,
            document_id=document_id,
            title=title,
            portal_link=portal_link,
            created_by=created_by,
            vendor_name=vendor_name,
            amount=amount,
            stage_name=stage_name
        )
    except Exception as e:
        logger.error(f"Failed to send workflow approval email for step {step.id}: {e}")
        # Create audit log entry for the failure
        try:
            from vendors.models import AuditLog
            AuditLog.objects.create(
                action='EMAIL_DELIVERY_FAILED',
                target_type=step.instance.module.upper(),
                target_id=str(doc.id),
                actioned_by='SYSTEM',
                comments=f"Failed to send workflow notification email to {getattr(user, 'email', 'unknown')}. Error: {str(e)}"
            )
        except Exception as audit_err:
            logger.error(f"Failed to write audit log for email failure: {audit_err}")

