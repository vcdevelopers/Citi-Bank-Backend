from rest_framework.permissions import BasePermission
from setups.models import RoleAccessMapping
from access_control.models import Role

def check_user_feature_permission(user, feature_key, action):
    if not user or not user.is_authenticated:
        return False
    if user.role == 'super_admin':
        return True

    # Strict boundary: Organizations can only be created or deleted by Super Admin
    if feature_key == 'core:organizations' and action in ('create', 'delete'):
        return False

    # Sites can be created or deleted by Super Admin or Client Admin (Org Admin)
    if feature_key == 'core:sites' and action in ('create', 'delete') and user.role not in ('super_admin', 'client_admin'):
        return False

    profile = getattr(user, 'profile', None)

    # Resolve Role object dynamically
    from access_control.models import Role, RoleModulePermission
    from setups.models import RoleAccessMapping

    role_obj = None
    if profile and profile.role:
        role_obj = profile.role
    elif profile and profile.site_id:
        role_obj = Role.objects.filter(role_name=user.role, site_id=profile.site_id, status='Active').first()
    
    if not role_obj:
        role_obj = Role.objects.filter(role_name=user.role, status='Active').first()

    # 1. Direct modern granular check: RoleModulePermission
    if role_obj:
        keys_to_check = [feature_key]
        if feature_key == 'procurement:qc':
            keys_to_check = ['procurement:qc', 'procurement:qc_checklists', 'procurement:inspections']
        mod_perms = RoleModulePermission.objects.filter(role=role_obj, module_key__in=keys_to_check)
        for mod_perm in mod_perms:
            if action == 'view' and mod_perm.can_view:
                return True
            if action == 'create' and mod_perm.can_create:
                return True
            if action in ('edit', 'update', 'modify') and (mod_perm.can_edit or mod_perm.can_create):
                return True
            if action == 'delete' and mod_perm.can_delete:
                return True
            if action == 'approve' and mod_perm.can_approve:
                return True

        if action == 'create':
            create_sub_key = f"{feature_key}_create"
            sub_mod_perm = RoleModulePermission.objects.filter(role=role_obj, module_key=create_sub_key).first()
            if sub_mod_perm and (sub_mod_perm.can_create or sub_mod_perm.can_view):
                return True

        # 2. Check RoleAccessMapping (check dept mapping, then fallback to global mapping)
        dept = getattr(profile, 'department', None) if profile else None
        dept_mapping = RoleAccessMapping.objects.filter(role=role_obj, department=dept).first() if dept else None
        global_mapping = RoleAccessMapping.objects.filter(role=role_obj, department=None).first()

        for mapping in (dept_mapping, global_mapping):
            if not mapping or not mapping.permissions:
                continue
            perms = mapping.permissions
            
            # Allow users who can manage GRNs to view purchase orders for selection
            if feature_key == 'procurement:orders' and action == 'view':
                grn_perms = perms.get('procurement:grn', {})
                if grn_perms.get('view') or grn_perms.get('create'):
                    return True

            feat_p = perms.get(feature_key, {})
            if feat_p.get(action) is True:
                return True
            if action in ('edit', 'update', 'modify') and (feat_p.get('edit') is True or feat_p.get('update') is True or feat_p.get('modify') is True):
                return True
            if action == 'create':
                sub_p = perms.get(f"{feature_key}_create", {})
                if sub_p.get('create') is True or sub_p.get('view') is True:
                    return True

        # 3. Dynamic role capabilities check
        if feature_key in ('procurement:indents', 'procurement:orders', 'procurement:rfqs'):
            if action in ('view', 'create') and role_obj.can_create_po:
                return True
            if action == 'approve' and role_obj.can_approve_po:
                return True
        if feature_key in ('procurement:inventory', 'procurement:grn', 'procurement:qc', 'procurement:items') and role_obj.can_manage_inventory:
            return True
        if feature_key == 'procurement:vendors' and role_obj.can_manage_vendors:
            return True
        if feature_key in ('procurement:payments', 'procurement:billing', 'procurement:expenses') and role_obj.can_manage_payments:
            return True
        if feature_key in ('core:users', 'core:departments') and role_obj.can_manage_users:
            return True
        if feature_key in ('core:users', 'core:departments', 'core:sites') and role_obj.can_manage_roles:
            return True
        if feature_key in ('reports:reports', 'reports:ai') and role_obj.can_export_reports:
            return True

    # 4. Site admin / Client admin administrative operational access within their assigned site
    if user.role in ('admin', 'client_admin'):
        if feature_key.startswith('procurement:') or feature_key.startswith('reports:'):
            return True
        if feature_key in ('core:users', 'core:departments', 'core:workflows', 'core:documentation'):
            return True

    return False


class RBACPermission(BasePermission):
    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False

        # Super Admin has full system access
        if request.user.role == 'super_admin':
            return True

        view_name = view.__class__.__name__

        # Always allow authenticated users to fetch organizations, sites, features, and vendors for UI rendering and dropdowns
        # Data isolation is strictly enforced within each ViewSet's get_queryset()
        if view_name in ('OrganizationViewSet', 'SiteViewSet', 'FeatureMasterViewSet', 'VendorViewSet') and request.method in ('GET', 'HEAD', 'OPTIONS'):
            return True

        mapping_dict = {
            'VendorViewSet': 'procurement:vendors',
            'ItemViewSet': 'procurement:items',
            'RateContractViewSet': 'procurement:contracts',
            'BudgetViewSet': 'procurement:budgets',
            'IndentViewSet': 'procurement:indents',
            'RFQViewSet': 'procurement:rfqs',
            'AuctionViewSet': 'procurement:auctions',
            'PurchaseOrderViewSet': 'procurement:orders',
            'GRNViewSet': 'procurement:grn',
            'ProductInspectionViewSet': 'procurement:qc',
            'QCGRNListView': 'procurement:qc',
            'QCGRNDetailView': 'procurement:qc',
            'QCGRNInspectView': 'procurement:qc',
            'AddStockView': 'procurement:inventory',
            'StockTransferViewSet': 'procurement:inventory_transfer',
            'MaterialIssueViewSet': 'procurement:inventory_issue',
            'ScrapDisposalViewSet': 'procurement:inventory_disposal',
            'InvoiceViewSet': 'procurement:billing',
            'PaymentProposalViewSet': 'procurement:payments',
            'ExpenseViewSet': 'procurement:expenses',
            'WorkflowViewSet': 'procurement:workflows',
            'WorkflowRuleViewSet': 'core:workflows',
            'ApprovalRequestViewSet': 'procurement:approvals',
            
            # Setup/master views
            'AppFeatureViewSet': 'core:users',
            'RoleAccessMappingViewSet': 'core:users',
            'FeatureMasterViewSet': 'core:users',
            'UsersHierarchyView': 'core:users',
            'AssignUserView': 'core:users',
            'OrganizationViewSet': 'core:organizations',
            'SiteViewSet': 'core:sites',
            'DepartmentViewSet': 'core:departments',
            'RoleViewSet': 'core:users',
            'RoleModulePermissionViewSet': 'core:users',
            'UserViewSet': 'core:users',
            'UserProfileViewSet': 'core:users',
        }

        feature_key = mapping_dict.get(view_name)
        if not feature_key:
            return True

        # Map HTTP method to action
        if request.method in ('GET', 'HEAD', 'OPTIONS'):
            action = 'view'
        elif request.method == 'POST':
            action = 'create'
        elif request.method in ('PUT', 'PATCH'):
            action = 'edit'
        elif request.method == 'DELETE':
            action = 'delete'
        else:
            return False

        try:
            return check_user_feature_permission(request.user, feature_key, action)
        except Exception as e:
            print(f"[RBAC ERROR] {request.user.email}: {e}")
            return False

def require_permission(feature_key, action):
    class DynamicPermission(BasePermission):
        def has_permission(self, request, view):
            if not request.user or not request.user.is_authenticated:
                return False
            if request.user.role == 'super_admin':
                return True
            
            if feature_key in ['core:organizations', 'core:sites']:
                if action == 'view':
                    return True
                if request.user.role not in ('super_admin', 'client_admin'):
                    return False
                
            try:
                return check_user_feature_permission(request.user, feature_key, action)
            except Exception as e:
                print("Permission check failed:", str(e))
                return False
    return DynamicPermission
