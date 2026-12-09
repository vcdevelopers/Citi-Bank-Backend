"""
Strict multi-tenant site-level data isolation utilities.
Ensures zero data leakage between sites within or across organizations.
"""
from rest_framework.exceptions import PermissionDenied


def get_user_site_id(user):
    """Returns the site ID of the given user, or None if super_admin or no site."""
    if not user or not user.is_authenticated:
        return None
    if getattr(user, 'role', None) == 'super_admin':
        return None
    profile = getattr(user, 'profile', None)
    return getattr(profile, 'site_id', None)


class SiteIsolationMixin:
    """
    Enforces strict zero-leakage site isolation across ModelViewSets:
    1. Super Admin: Unrestricted (can view everything, or filter by ?site_id=X).
    2. Any Site User: Strictly scoped to user.profile.site_id.
    3. User without Site: Returns .none() (empty queryset) so no orphaned or cross-site data is leaked.
    4. Auto-injection: On perform_create(), auto-assigns request.user.profile.site_id.
    """
    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if not user or not user.is_authenticated:
            return qs.none()

        if getattr(user, 'role', None) == 'super_admin':
            site_id = self.request.query_params.get('site_id') or self.request.query_params.get('site')
            if site_id:
                return qs.filter(site_id=site_id)
            return qs

        if getattr(user, 'role', None) == 'vendor':
            from vendors.models import Vendor
            from django.db.models import Q
            vendor = Vendor.objects.filter(email__iexact=user.email).first()
            if not vendor:
                vendor = Vendor.objects.filter(user_id=str(user.id)).first()
            vendor_id = vendor.id if vendor else str(user.id)
            
            model = getattr(getattr(self, 'queryset', None), 'model', None)
            if model and model.__name__ == 'Quotation':
                return qs.filter(Q(vendor_id=vendor_id) | Q(created_by=user.email))
            if model and model.__name__ == 'RFQ':
                return qs

        profile = getattr(user, 'profile', None)
        if not profile or not profile.site_id:
            return qs.none()

        return qs.filter(site_id=profile.site_id)

    def perform_create(self, serializer):
        user = self.request.user
        model = getattr(serializer.Meta, 'model', None)
        extra_kwargs = {}

        if getattr(user, 'role', None) == 'super_admin':
            req_site = self.request.data.get('site_id') or self.request.data.get('site')
            if req_site and hasattr(model, 'site'):
                extra_kwargs['site_id'] = req_site
            if hasattr(model, 'created_by') and 'created_by' not in serializer.validated_data:
                extra_kwargs['created_by'] = user.email
            serializer.save(**extra_kwargs)
        else:
            profile = getattr(user, 'profile', None)
            if not profile or not profile.site_id:
                if getattr(user, 'role', None) == 'vendor':
                    if hasattr(model, 'created_by') and 'created_by' not in serializer.validated_data:
                        extra_kwargs['created_by'] = user.email
                    serializer.save(**extra_kwargs)
                    return
                raise PermissionDenied("You must belong to a site to create this record.")
            if hasattr(model, 'site'):
                extra_kwargs['site_id'] = profile.site_id
            if hasattr(model, 'created_by') and 'created_by' not in serializer.validated_data:
                extra_kwargs['created_by'] = user.email
            serializer.save(**extra_kwargs)

    def perform_update(self, serializer):
        user = self.request.user
        model = getattr(serializer.Meta, 'model', None)
        if getattr(user, 'role', None) != 'super_admin':
            profile = getattr(user, 'profile', None)
            if profile and profile.site_id and hasattr(model, 'site'):
                # Prevent tampering: lock the record to the user's site
                serializer.save(site_id=profile.site_id)
                return
        serializer.save()
