from rest_framework import serializers
from .models import User, UserProfile

class UserProfileSerializer(serializers.ModelSerializer):
    organization_id = serializers.IntegerField(
        source="organization.id",
        read_only=True
    )
    organization_name = serializers.CharField(
        source="organization.name",
        read_only=True
    )
    site_id = serializers.IntegerField(
        source="site.id",
        read_only=True
    )
    site_name = serializers.CharField(
        source="site.name",
        read_only=True
    )
    site_module_configuration = serializers.JSONField(
        source="site.module_configuration",
        read_only=True
    )
    department_id = serializers.IntegerField(
        source="department.id",
        read_only=True
    )
    department_name = serializers.CharField(
        source="department.name",
        read_only=True
    )

    class Meta:
        model = UserProfile
        fields = '__all__'

class UserSerializer(serializers.ModelSerializer):
    profile = UserProfileSerializer(read_only=True)
    permissions = serializers.SerializerMethodField()
    organization_name = serializers.SerializerMethodField()
    site_name = serializers.SerializerMethodField()
    department_name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'name', 'role', 'department', 'tower', 'is_active',
            'created_at', 'updated_at', 'profile', 'permissions', 'force_password_change',
            'organization_name', 'site_name', 'department_name'
        ]

    def get_organization_name(self, obj):
        profile = getattr(obj, 'profile', None)
        if profile and profile.organization:
            return profile.organization.name
        return None

    def get_site_name(self, obj):
        profile = getattr(obj, 'profile', None)
        if profile and profile.site:
            return profile.site.name
        return None

    def get_department_name(self, obj):
        profile = getattr(obj, 'profile', None)
        if profile and profile.department:
            return profile.department.name
        if profile and getattr(profile, 'department_id', None):
            from organizations.models import Department
            d = Department.objects.filter(id=profile.department_id).first()
            if d:
                return d.name
        if obj.department:
            if str(obj.department).isdigit():
                from organizations.models import Department
                d = Department.objects.filter(id=int(obj.department)).first()
                if d:
                    return d.name
                return None
            return obj.department
        return None

    def get_permissions(self, obj):
        from setups.models import RoleAccessMapping
        from access_control.models import Role, RoleModulePermission

        # 1. Start with role-level permissions
        role_permissions = {}

        profile = getattr(obj, 'profile', None)
        dept = getattr(profile, 'department', None) if profile else None
        site = getattr(profile, 'site', None) if profile else None
        role_obj = getattr(profile, 'role', None) if profile else None
        if not role_obj and obj.role:
            if profile and profile.site_id:
                role_obj = Role.objects.filter(role_name__iexact=obj.role, site_id=profile.site_id).first()
            if not role_obj and profile and profile.organization_id:
                role_obj = Role.objects.filter(role_name__iexact=obj.role, organization_id=profile.organization_id).first()
            if not role_obj:
                role_obj = Role.objects.filter(role_name__iexact=obj.role, organization__isnull=True).first()
            if not role_obj:
                role_obj = Role.objects.filter(role_name__iexact=obj.role).first()

        # Strict restriction: Inactive roles receive no permissions (except super_admin)
        if obj.role != 'super_admin' and role_obj and role_obj.status != 'Active':
            return {}

        # 1. Primary Source of Truth: Check granular RoleModulePermission table directly
        if role_obj:
            rmp_qs = RoleModulePermission.objects.filter(role=role_obj)
            if rmp_qs.exists():
                for rp in rmp_qs:
                    role_permissions[rp.module_key] = {
                        'view': rp.can_view,
                        'create': rp.can_create,
                        'edit': rp.can_edit,
                        'delete': rp.can_delete,
                        'approve': rp.can_approve
                    }

        # 2. Fallback to RoleAccessMapping if no direct RoleModulePermission entries exist
        if not role_permissions:
            dept_perms = {}
            if dept:
                dept_mapping = (
                    RoleAccessMapping.objects.filter(role=role_obj, department=dept).order_by('-id').first()
                    if role_obj
                    else RoleAccessMapping.objects.filter(role__role_name__iexact=obj.role, department=dept).order_by('-id').first()
                )
                if dept_mapping:
                    dept_perms = dict(dept_mapping.permissions or {})

            global_perms = {}
            global_mapping = (
                RoleAccessMapping.objects.filter(role=role_obj, department=None).order_by('-id').first()
                if role_obj
                else RoleAccessMapping.objects.filter(role__role_name__iexact=obj.role, department=None).order_by('-id').first()
            )

            if global_mapping:
                global_perms = dict(global_mapping.permissions or {})

            # Merge both permission dictionaries using a logical OR
            all_keys = set(dept_perms.keys()).union(set(global_perms.keys()))
            for key in all_keys:
                d_perms = dept_perms.get(key, {})
                g_perms = global_perms.get(key, {})
                
                merged = {}
                action_keys = set(d_perms.keys()).union(set(g_perms.keys()))
                for act in action_keys:
                    merged[act] = bool(d_perms.get(act, False) or g_perms.get(act, False))
                    
                role_permissions[key] = merged

        # 3. Always ensure core:dashboard is present so user can see the dashboard
        dashboard_perm = {'view': True, 'create': False, 'edit': False, 'modify': False, 'cancel': False, 'delete': False}
        role_permissions.setdefault('core:dashboard', dashboard_perm)

        # 3. If user is super_admin — return all permissions without filtering
        if obj.role == 'super_admin':
            return role_permissions

        # 3.5 STRICT BOUNDARY: Forcefully strip Sites and Organizations from anyone who is not Super Admin
        super_admin_only_keys = ['core:organizations', 'core:sites']
        for sa_key in super_admin_only_keys:
            if sa_key in role_permissions:
                del role_permissions[sa_key]

        # 4. Intersect with site's module_configuration if user belongs to a site
        if site and site.module_configuration and isinstance(site.module_configuration, dict):
            module_cfg = site.module_configuration

            # Explicitly remove any disallowed features
            for cfg_key, is_enabled in module_cfg.items():
                if is_enabled is False:
                    role_permissions.pop(cfg_key, None)
                    short_k = cfg_key.split(':', 1)[1] if ':' in cfg_key else cfg_key
                    role_permissions.pop(short_k, None)
                    role_permissions.pop(f'procurement:{short_k}', None)
                    role_permissions.pop(f'core:{short_k}', None)
                    role_permissions.pop(f'reports:{short_k}', None)

            # Build the allowed feature keys from site module config
            allowed_keys = set()
            for cfg_key, is_enabled in module_cfg.items():
                if is_enabled:
                    allowed_keys.add(cfg_key)
                    if ':' in cfg_key:
                        allowed_keys.add(cfg_key)
                        short_k = cfg_key.split(':', 1)[1]
                        allowed_keys.add(short_k)
                    else:
                        allowed_keys.add(f'procurement:{cfg_key}')
                        allowed_keys.add(f'core:{cfg_key}')
                        allowed_keys.add(f'reports:{cfg_key}')

            # Always allow dashboard so user can access the app
            allowed_keys.update({'core:dashboard', 'reports:dashboard', 'dashboard'})

            if allowed_keys and role_permissions:
                filtered = {}
                for perm_key, perms in role_permissions.items():
                    short_k = perm_key.split(':', 1)[1] if ':' in perm_key else perm_key
                    if perm_key in allowed_keys or short_k in allowed_keys or perm_key in ('core:dashboard', 'reports:dashboard'):
                        filtered[perm_key] = perms
                filtered.setdefault('core:dashboard', dashboard_perm)
                role_permissions = filtered

        # --- DEBUG DUMP ---
        try:
            import json
            import os
            debug_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'debug_perms.txt')
            with open(debug_path, 'w') as f:
                f.write(f"Role: {obj.role}\n")
                if site and site.module_configuration:
                    f.write(f"Site CFG: {json.dumps(site.module_configuration)}\n")
                f.write(f"Final Perms: {json.dumps(role_permissions, indent=2)}\n")
        except Exception:
            pass
        # ------------------

        return role_permissions
