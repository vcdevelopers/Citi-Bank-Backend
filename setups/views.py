from rest_framework import viewsets, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated, AllowAny
from access_control.permissions import RBACPermission
from .models import AppModule, AppFeature, RoleAccessMapping
from .serializers import AppModuleSerializer, AppFeatureSerializer, RoleAccessMappingSerializer
from users.models import User, UserProfile

class AppFeatureViewSet(viewsets.ModelViewSet):
    queryset = AppFeature.objects.all()
    serializer_class = AppFeatureSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

class RoleAccessMappingViewSet(viewsets.ModelViewSet):
    queryset = RoleAccessMapping.objects.all()
    serializer_class = RoleAccessMappingSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    def get_queryset(self):
        queryset = super().get_queryset()
        role_id = self.request.query_params.get('role')
        if role_id:
            queryset = queryset.filter(role_id=role_id)
        return queryset

    @action(detail=False, methods=['post'])
    def sync_mapping(self, request):
        role_id = request.data.get('role_id')
        permissions_data = request.data.get('permissions', {})

        if not role_id:
            return Response({"error": "role_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            mapping = RoleAccessMapping.objects.filter(role_id=role_id).first()
            if mapping:
                mapping.permissions = permissions_data
                mapping.save(update_fields=['permissions'])
                created = False
            else:
                mapping = RoleAccessMapping.objects.create(
                    role_id=role_id,
                    permissions=permissions_data
                )
                created = True
            return Response({"message": "Mapping synced successfully", "created": created})
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class FeatureMasterViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = AppModule.objects.prefetch_related('appfeature_set').all().order_by('module_order')
    serializer_class = AppModuleSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    # Map name field to title in query for frontend compatibility
    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        data = []
        for mod in queryset:
            features = AppFeature.objects.filter(module=mod)
            items = [{"id": f.id, "feature_key": f.feature_key, "key": f.feature_key, "label": f.label} for f in features]
            data.append({
                "id": mod.id,
                "title": mod.name,
                "order": mod.module_order,
                "items": items
            })
        return Response(data)

class UsersHierarchyView(APIView):
    permission_classes = [IsAuthenticated, RBACPermission]

    def get(self, request):
        users = User.objects.all()
        data = []
        for u in users:
            org_name = ""
            site_name = ""
            dept_name = ""
            role_name = u.role
            
            # Retrieve profile fields if they exist
            profile = UserProfile.objects.filter(user=u).first()
            if profile:
                from organizations.models import Organization, Site, Department
                if profile.organization_id:
                    org = Organization.objects.filter(id=profile.organization_id).first()
                    if org: org_name = org.name
                if profile.site_id:
                    site = Site.objects.filter(id=profile.site_id).first()
                    if site: site_name = site.name
                if profile.department_id:
                    dept = Department.objects.filter(id=profile.department_id).first()
                    if dept: dept_name = dept.name
                if profile.role:
                    role_name = profile.role.role_name
                elif profile.role_name:
                    role_name = profile.role_name
            
            data.append({
                "user_id": str(u.id),
                "user_name": u.name,
                "email": u.email,
                "rbac_role": role_name,
                "organization_name": org_name,
                "site_name": site_name,
                "department_name": dept_name
            })
        return Response(data)

class AssignUserView(APIView):
    permission_classes = [IsAuthenticated, RBACPermission]

    def post(self, request):
        user_id = request.data.get('user_id')
        organization_id = request.data.get('organization_id')
        site_id = request.data.get('site_id')
        department_id = request.data.get('department_id')
        role_name = request.data.get('role_name')

        try:
            user = User.objects.get(id=user_id)
            if role_name:
                user.role = role_name
                user.save()

            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.organization_id = organization_id
            profile.site_id = site_id
            profile.department_id = department_id
            if role_name:
                profile.role_name = role_name
            profile.save()

            return Response({"message": "User hierarchy assigned successfully"})
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

from .models import InventoryMasterField
from .serializers import InventoryMasterFieldSerializer
from organizations.models import Organization

class InventoryMasterFieldViewSet(viewsets.ModelViewSet):
    queryset = InventoryMasterField.objects.all()
    serializer_class = InventoryMasterFieldSerializer
    permission_classes = [AllowAny] # Using AllowAny for simpler integration, or IsAuthenticated based on setup
    
    def get_queryset(self):
        queryset = super().get_queryset()
        field_type = self.request.query_params.get('field_type')
        if field_type:
            queryset = queryset.filter(field_type=field_type)
        return queryset

class BrandingView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        user = request.user if (request.user and request.user.is_authenticated) else None
        org = None
        if user:
            profile = getattr(user, 'profile', None)
            if profile and profile.organization_id:
                org = Organization.objects.filter(id=profile.organization_id).first()
        if not org:
            org = Organization.objects.first()

        brand_name = (org.company_name or org.name) if org else "CitiBank CampusSpend"
        brand_logo = (org.logo or "") if org else ""
        tagline = "Enterprise Procurement & Campus Spend"

        return Response({
            "brand_name": brand_name,
            "brand_logo": brand_logo,
            "tagline": tagline,
            "organization_id": org.id if org else None
        })

    def post(self, request):
        if not request.user or not request.user.is_authenticated:
            return Response({"error": "Authentication required"}, status=status.HTTP_401_UNAUTHORIZED)
        
        user = request.user
        # Check permissions dynamically without hardcoding role names
        if user.role != 'super_admin':
            from setups.models import RoleAccessMapping
            profile = getattr(user, 'profile', None)
            dept = getattr(profile, 'department', None) if profile else None
            mapping = RoleAccessMapping.objects.filter(role__role_name__iexact=user.role)
            if dept:
                mapping = mapping.filter(department=dept)
            role_map = mapping.first()
            if role_map and role_map.permissions:
                p = role_map.permissions.get('core:branding')
                if p and p.get('modify') is False and p.get('create') is False and p.get('view') is False:
                    return Response({"error": "You do not have permission to modify branding."}, status=status.HTTP_403_FORBIDDEN)

        brand_name = request.data.get('brand_name')
        brand_logo = request.data.get('brand_logo')
        tagline = request.data.get('tagline', '')

        user = request.user
        profile = getattr(user, 'profile', None)
        org = None
        if profile and profile.organization_id:
            org = Organization.objects.filter(id=profile.organization_id).first()
        elif profile and getattr(profile, 'site', None) and getattr(profile.site, 'organization_id', None):
            org = Organization.objects.filter(id=profile.site.organization_id).first()
        if not org:
            org = Organization.objects.first()

        if org:
            update_fields = ['updated_at']
            if brand_name:
                org.company_name = brand_name
                update_fields.append('company_name')
            if brand_logo is not None:
                org.logo = brand_logo
                update_fields.append('logo')
            
            try:
                org.save(update_fields=list(set(update_fields)))
            except Exception:
                org.save()

        return Response({
            "message": "Branding updated successfully",
            "brand_name": brand_name or (org.company_name if org else "CitiBank CampusSpend"),
            "brand_logo": brand_logo if brand_logo is not None else (org.logo if org else ""),
            "tagline": tagline
        })


class TenderingConfigView(APIView):
    permission_classes = [IsAuthenticated]

    def _get_site_id(self, request):
        if request.user.role == 'super_admin':
            return request.query_params.get('site_id') or request.data.get('site_id')
        profile = getattr(request.user, 'profile', None)
        return getattr(profile, 'site_id', None) if profile else None

    def get(self, request):
        from .models import TenderingConfig
        site_id = self._get_site_id(request)
        config = TenderingConfig.objects.filter(site_id=site_id).first() if site_id else TenderingConfig.objects.filter(site__isnull=True).first()
        return Response({
            "sealed_bidding_enabled": bool(config.sealed_bidding_enabled) if config else False,
            "has_open_code": bool(config and config.tender_open_code),
            "site_id": site_id,
        })

    def post(self, request):
        from .models import TenderingConfig
        site_id = self._get_site_id(request)
        config, _ = TenderingConfig.objects.get_or_create(site_id=site_id)
        if 'sealed_bidding_enabled' in request.data:
            config.sealed_bidding_enabled = bool(request.data.get('sealed_bidding_enabled'))
        new_code = (request.data.get('tender_open_code') or '').strip()
        if new_code:
            config.tender_open_code = new_code
        config.save()
        return Response({
            "message": "Tendering & Auction settings saved.",
            "sealed_bidding_enabled": config.sealed_bidding_enabled,
            "has_open_code": bool(config.tender_open_code),
            "site_id": site_id,
        })
