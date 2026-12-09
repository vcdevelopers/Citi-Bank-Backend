from django.contrib import admin
from .models import Role, RoleModulePermission


@admin.register(Role)
class RoleAdmin(admin.ModelAdmin):
    list_display = (
        'role_name',
        'role_code',
        'organization_display',
        'site_display',
        'access_level',
        'approval_limit',
        'status',
        'is_system_role',
        'created_at',
    )
    list_filter = ('status', 'access_level', 'is_system_role', 'dashboard_type')
    search_fields = ('role_name', 'role_code', 'description')
    readonly_fields = ('created_at', 'updated_at')
    actions = ['delete_selected']
    actions_on_top = True
    actions_on_bottom = True
    actions_selection_counter = True

    def organization_display(self, obj):
        if obj.organization:
            return obj.organization.name or f"Organization #{obj.organization.id}"
        return "-"
    organization_display.short_description = "Organization"
    organization_display.admin_order_field = 'organization__name'

    def site_display(self, obj):
        if obj.site:
            return obj.site.name or f"Site #{obj.site.id}"
        return "-"
    site_display.short_description = "Site"
    site_display.admin_order_field = 'site__name'


@admin.register(RoleModulePermission)
class RoleModulePermissionAdmin(admin.ModelAdmin):
    list_display = (
        'role',
        'module_key',
        'can_view',
        'can_create',
        'can_edit',
        'can_delete',
        'can_approve',
    )
    list_filter = ('module_key', 'can_view', 'can_create', 'can_edit', 'can_delete', 'can_approve')
    search_fields = ('role__role_name', 'module_key')
