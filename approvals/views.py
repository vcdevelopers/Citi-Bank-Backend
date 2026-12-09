from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import ValidationError
from utils.site_isolation import SiteIsolationMixin
from .models import ApprovalRequest
from .serializers import ApprovalRequestSerializer

class ApprovalRequestViewSet(SiteIsolationMixin, viewsets.ModelViewSet):
    serializer_class = ApprovalRequestSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        queryset = ApprovalRequest.objects.all()
        if user.role != 'super_admin':
            profile = getattr(user, 'profile', None)
            if not profile or not profile.site_id:
                return queryset.none()
            queryset = queryset.filter(site_id=profile.site_id, assigned_to=user)
        status_param = self.request.query_params.get('status', 'pending')
        if status_param and status_param != 'all':
            queryset = queryset.filter(status=status_param)
        return queryset

    @action(detail=False, methods=['get'], url_path='my-pending')
    def my_pending(self, request):
        user = request.user
        queryset = ApprovalRequest.objects.filter(assigned_to=user, status='pending')
        if user.role != 'super_admin':
            profile = getattr(user, 'profile', None)
            if not profile or not profile.site_id:
                return Response([])
            queryset = queryset.filter(site_id=profile.site_id)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def perform_create(self, serializer):
        user = self.request.user
        extra_kwargs = {'requested_by': user}
        if user.role != 'super_admin':
            profile = getattr(user, 'profile', None)
            if profile and profile.site_id:
                extra_kwargs['site_id'] = profile.site_id
        serializer.save(**extra_kwargs)

    def partial_update(self, request, *args, **kwargs):
        # Allow updating status and remarks only
        allowed_keys = {'status', 'remarks'}
        # Filter request keys. If request.data is a QueryDict, we convert keys.
        keys = set(request.data.keys())
        extra_keys = keys - allowed_keys
        if extra_keys:
            raise ValidationError(f"Only status and remarks can be updated. Extra keys: {list(extra_keys)}")
        return super().partial_update(request, *args, **kwargs)

    def _action_via_workflow(self, approval, action_type, user, remarks=''):
        """Route approval/rejection uniformly through the dynamic workflow engine."""
        from workflows.models import WorkflowInstance, WorkflowStep
        from workflows.engine import action_workflow_step, initialize_workflow, can_user_action_step

        entity_to_module = {
            'indent': 'indents',
            'purchase_order': 'orders',
            'grn': 'grns',
            'invoice': 'invoices',
            'expense': 'expenses',
            'payment': 'payments',
            'rfq': 'rfqs',
            'budget': 'budgets',
        }
        module_key = entity_to_module.get(approval.entity_type)
        if not module_key:
            return None

        instance = WorkflowInstance.objects.filter(
            module=module_key, entity_id=str(approval.entity_id)
        ).first()
        if not instance:
            try:
                initialize_workflow(module_key, str(approval.entity_id), approval.requested_by or user)
                instance = WorkflowInstance.objects.filter(
                    module=module_key, entity_id=str(approval.entity_id)
                ).first()
            except Exception as init_err:
                import logging
                logging.getLogger(__name__).warning(f"Could not auto-initialize workflow for {module_key}/{approval.entity_id}: {init_err}")

        if not instance:
            return None

        pending_steps = WorkflowStep.objects.select_related('instance').filter(
            instance=instance, status='pending'
        ).order_by('step_sequence')

        matching_step = next((s for s in pending_steps if can_user_action_step(user, s)), None)
        if not matching_step:
            return None

        return action_workflow_step(
            matching_step.id,
            action_type,
            user,
            comments=remarks
        )

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        approval = self.get_object()

        if 'remarks' in request.data:
            approval.remarks = request.data['remarks']

        try:
            doc = self._action_via_workflow(approval, 'approve', request.user, approval.remarks or '')
            if doc is not None:
                approval.status = 'approved'
                approval.save()
                if doc.status == 'approved':
                    return Response({
                        'status': 'Approved',
                        'message': 'Document approved via dynamic workflow engine.'
                    })
                return Response({
                    'status': 'Forwarded',
                    'message': f"Approval forwarded to {getattr(doc, 'current_approver', 'next stage')}"
                })
        except PermissionError as pe:
            return Response({'error': str(pe)}, status=status.HTTP_403_FORBIDDEN)
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to advance workflow from ApprovalRequest: {e}")

        approval.status = 'approved'
        approval.save()
        serializer = self.get_serializer(approval)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        approval = self.get_object()

        remarks = request.data.get('remarks', '').strip()
        if not remarks:
            raise ValidationError("Rejection reason is required before submitting the rejection.")

        approval.status = 'rejected'
        approval.remarks = remarks
        approval.save()

        try:
            self._action_via_workflow(approval, 'reject', request.user, remarks)
        except PermissionError as pe:
            return Response({'error': str(pe)}, status=status.HTTP_403_FORBIDDEN)
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to reject workflow from ApprovalRequest: {e}")

        serializer = self.get_serializer(approval)
        return Response(serializer.data)
