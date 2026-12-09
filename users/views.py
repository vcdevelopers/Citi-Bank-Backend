from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status, viewsets
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.decorators import action
from rest_framework_simplejwt.tokens import RefreshToken
from access_control.permissions import RBACPermission
from .models import User, UserProfile
from .serializers import UserSerializer, UserProfileSerializer


class MeView(APIView):
    """Return the authenticated user's current data with fresh permissions."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:

            serializer = UserSerializer(request.user)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class LoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = request.data.get('email')
        password = request.data.get('password')

        if email:
            email = email.strip()

        print(f"--- LOGIN ATTEMPT --- Email: '{email}', Password length: {len(password) if password else 0}")

        if not email or not password:
            return Response({'error': 'Email and password are required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            user = User.objects.filter(email__iexact=email).first()
            if not user:
                print("LOGIN FAILED: User not found")
                return Response({'error': 'Invalid email or password'}, status=status.HTTP_401_UNAUTHORIZED)
            
            if not user.check_password(password):
                print("LOGIN FAILED: Incorrect password")
                return Response({'error': 'Invalid email or password'}, status=status.HTTP_401_UNAUTHORIZED)

            refresh = RefreshToken.for_user(user)
            serializer = UserSerializer(user)
            return Response({
                'token': str(refresh.access_token),
                'user': serializer.data,
                'force_password_change': user.force_password_change
            }, status=status.HTTP_200_OK)

        except Exception as e:
            import traceback
            error_trace = traceback.format_exc()
            print("LOGIN EXCEPTION:", error_trace)
            return Response({'error': f"Internal Server Error: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class RegisterView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        data = request.data
        email = data.get('email')
        password = data.get('password')
        name = data.get('name')
        role = data.get('role', 'employee')
        department = data.get('department')
        tower = data.get('tower')

        # Validation checks on target role
        if role in ('super_admin', 'client_admin', 'admin'):
            if not request.user or not request.user.is_authenticated:
                return Response({'error': 'Authentication required to create admin/staff roles.'}, status=status.HTTP_401_UNAUTHORIZED)
            
            requester_role = request.user.role
            if role == 'super_admin' and requester_role != 'super_admin':
                return Response({'error': 'Only Super Admin can create Super Admins.'}, status=status.HTTP_403_FORBIDDEN)
            if role == 'client_admin' and requester_role != 'super_admin':
                return Response({'error': 'Only Super Admin can create Organization Admins.'}, status=status.HTTP_403_FORBIDDEN)
            if role == 'admin' and requester_role not in ('super_admin', 'client_admin', 'admin'):
                return Response({'error': 'Only Super Admin, Organization Admin, or Admin can create Admin users.'}, status=status.HTTP_403_FORBIDDEN)

        if not email or not name:
            return Response({'error': 'Missing required fields: email, name'}, status=status.HTTP_400_BAD_REQUEST)

        if User.objects.filter(email=email).exists():
            return Response({'error': 'Email already in use'}, status=status.HTTP_409_CONFLICT)

        # Use default password if not provided
        if not password:
            password = "Demo@123"

        try:
            user = User.objects.create_user(
                email=email,
                name=name,
                role=role,
                department=department,
                tower=tower
            )
            print("PASSWORD USED:", password)
            user.set_password(password)
            user.force_password_change = False
            user.save()
            
            # Extract organization context from payload or inherit from authenticated requester
            org_id = data.get('organization_id') or data.get('organization')
            if not org_id and request.user and request.user.is_authenticated:
                requester_profile = getattr(request.user, 'profile', None)
                if requester_profile:
                    org_id = requester_profile.organization_id

            # Initialize profile
            profile = UserProfile.objects.create(user=user, role_name=role)
            if org_id:
                profile.organization_id = org_id
                profile.save()

            try:
                from utils.email_helper import send_employee_onboarding_email
                send_employee_onboarding_email(
                    email=email,
                    name=name,
                    password=password,
                    role=role
                )
            except Exception as email_err:
                print("ONBOARDING EMAIL ERROR:", str(email_err))

            refresh = RefreshToken.for_user(user)
            serializer = UserSerializer(user)

            return Response({
                'token': str(refresh.access_token),
                'user': serializer.data
            }, status=status.HTTP_201_CREATED)

        except Exception as e:
            print("REGISTER ERROR:", str(e))
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class UserProfileViewSet(viewsets.ModelViewSet):
    queryset = UserProfile.objects.all()
    serializer_class = UserProfileSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if not user or not user.is_authenticated:
            return qs.none()
        if user.role != 'super_admin':
            profile = getattr(user, 'profile', None)
            if not profile or not profile.site_id:
                return qs.none()
            qs = qs.filter(site_id=profile.site_id)
        return qs

    def create(self, request, *args, **kwargs):
        user_id = request.data.get('user')
        if not user_id:
            return Response({"error": "user field is required"}, status=status.HTTP_400_BAD_REQUEST)
            
        profile = UserProfile.objects.filter(user_id=user_id).first()
        if profile:
            serializer = self.get_serializer(profile, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            self.perform_update(serializer)
            return Response(serializer.data, status=status.HTTP_200_OK)
        else:
            return super().create(request, *args, **kwargs)


class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all()
    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated, RBACPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if not user or not user.is_authenticated:
            return qs.none()
        if user.role == 'super_admin':
            org_id = self.request.query_params.get('organization_id')
            site_id = self.request.query_params.get('site_id')
            if org_id:
                qs = qs.filter(profile__organization_id=org_id)
            if site_id:
                qs = qs.filter(profile__site_id=site_id)
        else:
            profile = getattr(user, 'profile', None)
            if not profile or not profile.site_id:
                return qs.none()
            qs = qs.filter(profile__site_id=profile.site_id)
        return qs

    def create(self, request, *args, **kwargs):
        data = request.data
        raw_email = data.get('email', '')
        email = raw_email.strip().lower() if raw_email else ''
        password = data.get('password')
        name = data.get('name', '').strip()
        role = data.get('role', 'employee')
        department_name = data.get('department')
        tower = data.get('tower')

        if not email or not name:
            return Response({
                'email': ['Email address is required.'] if not email else [],
                'name': ['Full name is required.'] if not name else []
            }, status=status.HTTP_400_BAD_REQUEST)

        import re
        if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
            return Response({
                'email': ['Please enter a valid email address.']
            }, status=status.HTTP_400_BAD_REQUEST)

        if User.objects.filter(email__iexact=email).exists():
            return Response({
                'email': ['A user with this email address already exists.']
            }, status=status.HTTP_409_CONFLICT)

        if not password:
            password = "Demo@123"

        user = User.objects.create_user(
            email=email,
            name=name,
            role=role,
            department=department_name,
            tower=tower
        )
        print("PASSWORD USED:", password)
        user.set_password(password)
        user.force_password_change = False
        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'role_name': role})
        
        org_id = data.get('organization_id') or data.get('organization')
        site_id = data.get('site_id') or data.get('site')
        
        if request.user and request.user.is_authenticated:
            requester_profile = getattr(request.user, 'profile', None)
            if request.user.role != 'super_admin':
                # ALWAYS force their own org and site — no overrides or cross-site creation allowed
                if requester_profile:
                    org_id = requester_profile.organization_id
                    site_id = requester_profile.site_id
        
        if org_id:
            profile.organization_id = org_id

        if site_id:
            profile.site_id = site_id
            
        profile.department_id = data.get('department_id') or data.get('department')
        profile.employee_id = data.get('employee_id')
        profile.designation = data.get('designation')
        profile.phone_number = data.get('phone_number') or data.get('mobile')
        profile.access_scope = data.get('access_scope', 'Department')
        profile.is_active = data.get('is_active', True)
        
        reporting_manager_id = data.get('reporting_manager') or data.get('reporting_manager_id')
        if reporting_manager_id:
            profile.reporting_manager_id = reporting_manager_id
            
        profile.save()

        try:
            from utils.email_helper import send_employee_onboarding_email
            send_employee_onboarding_email(
                email=email,
                name=name,
                password=password,
                role=role
            )
        except Exception as email_err:
            print("ONBOARDING EMAIL ERROR:", str(email_err))

        serializer = UserSerializer(user)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()  # get_object respects get_queryset scope — admin can't touch other sites
        data = request.data

        if 'email' in data:
            new_email = str(data['email']).strip().lower()
            if not new_email:
                return Response({'email': ['Email address cannot be empty.']}, status=status.HTTP_400_BAD_REQUEST)
            import re
            if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', new_email):
                return Response({'email': ['Please enter a valid email address.']}, status=status.HTTP_400_BAD_REQUEST)
            if User.objects.filter(email__iexact=new_email).exclude(id=instance.id).exists():
                return Response({'email': ['A user with this email address already exists.']}, status=status.HTTP_409_CONFLICT)
            instance.email = new_email
        if 'name' in data:
            instance.name = data['name']
        if 'role' in data:
            instance.role = data['role']
        if 'department' in data:
            instance.department = data['department']
        if 'tower' in data:
            instance.tower = data['tower']
        if 'is_active' in data:
            instance.is_active = data['is_active']
        
        if 'password' in data and data['password']:
            instance.set_password(data['password'])
            
        instance.save()

        profile, _ = UserProfile.objects.get_or_create(user=instance)
        
        if 'role' in data:
            profile.role_name = data['role']
            from access_control.models import Role as DBRole
            db_role = DBRole.objects.filter(role_name=data['role']).first()
            if db_role:
                profile.role = db_role

        # For admin users: never allow changing org_id or site_id
        if request.user.role == 'super_admin':
            if 'organization_id' in data or 'organization' in data:
                profile.organization_id = data.get('organization_id') or data.get('organization')
            if 'site_id' in data or 'site' in data:
                profile.site_id = data.get('site_id') or data.get('site')
        # else: org/site stays unchanged for admin users

        if 'department_id' in data or 'department' in data:
            profile.department_id = data.get('department_id') or data.get('department')
        if 'employee_id' in data:
            profile.employee_id = data['employee_id']
        if 'designation' in data:
            profile.designation = data['designation']
        if 'mobile' in data or 'phone_number' in data:
            profile.phone_number = data.get('phone_number') or data.get('mobile')
        if 'access_scope' in data:
            profile.access_scope = data['access_scope']
        if 'is_active' in data:
            profile.is_active = data['is_active']
        if 'reporting_manager' in data or 'reporting_manager_id' in data:
            profile.reporting_manager_id = data.get('reporting_manager') or data.get('reporting_manager_id')

        profile.save()

        serializer = UserSerializer(instance)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def pending(self, request):
        qs = self.get_queryset().filter(is_active=False)
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        user = self.get_object()
        user.is_active = True
        user.save()
        profile = getattr(user, 'profile', None)
        if profile:
            profile.is_active = True
            profile.save()
        return Response({"success": True, "message": "User approved successfully"})

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        user = self.get_object()
        user.delete()
        return Response({"success": True, "message": "User rejected successfully"})

    @action(detail=False, methods=['post'], url_path='bulk-delete')
    def bulk_delete(self, request):
        ids = request.data.get('ids', [])
        if not ids:
            return Response({'error': 'No ids provided'}, status=status.HTTP_400_BAD_REQUEST)
        qs = self.get_queryset().filter(id__in=ids)
        # Prevent logged-in user from deleting their own account
        qs = qs.exclude(id=request.user.id)
        deleted_count = 0
        for item in qs:
            item.delete()
            deleted_count += 1
        return Response({'deleted': deleted_count, 'message': f'Successfully deleted {deleted_count} users.'}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='change-password')
    def change_password(self, request, pk=None):
        user = self.get_object()
        new_password = request.data.get('password') or request.data.get('new_password')
        if not new_password:
            return Response({"error": "New password is required"}, status=status.HTTP_400_BAD_REQUEST)
        user.set_password(new_password)
        user.force_password_change = False
        user.save()

        send_email = request.data.get('send_email', False)
        email_sent = False
        if send_email:
            try:
                from utils.email_helper import send_employee_onboarding_email
                send_employee_onboarding_email(
                    email=user.email,
                    name=user.name,
                    password=new_password,
                    role=user.role,
                    user=user
                )
                email_sent = True
            except Exception as e:
                print("EMAIL SEND ERROR:", str(e))

        return Response({
            "success": True,
            "message": "Password changed successfully." + (" Credentials sent to email." if email_sent else "")
        })

    @action(detail=True, methods=['post'], url_path='send-credentials')
    def send_credentials(self, request, pk=None):
        user = self.get_object()
        password = request.data.get('password')
        if not password:
            import secrets, string
            alphabet = string.ascii_letters + string.digits + "@#$"
            password = ''.join(secrets.choice(alphabet) for _ in range(10))
            user.set_password(password)
            user.force_password_change = False
            user.save()

        try:
            from utils.email_helper import send_employee_onboarding_email
            send_employee_onboarding_email(
                email=user.email,
                name=user.name,
                password=password,
                role=user.role,
                user=user
            )
            return Response({
                "success": True,
                "message": f"Credentials successfully triggered to {user.email}.",
                "temp_password": password
            })
        except Exception as e:
            return Response({
                "warning": f"Password was set but email delivery encountered an issue: {str(e)}",
                "temp_password": password
            }, status=status.HTTP_200_OK)



class CompatibilityAssignUserView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user_id = request.data.get('userId') or request.data.get('user_id')
        organization_id = request.data.get('organizationId') or request.data.get('organization_id')
        site_id = request.data.get('siteId') or request.data.get('site_id')
        department_id = request.data.get('departmentId') or request.data.get('department_id')
        role_name = request.data.get('role') or request.data.get('role_name')
        requester_role = request.user.role

        try:
            user = User.objects.get(id=user_id)
            
            # If the user being modified is a super_admin or client_admin, only a super_admin can modify them
            if user.role == 'super_admin' and requester_role != 'super_admin':
                return Response({'error': 'Only Super Admin can modify a Super Admin user.'}, status=status.HTTP_403_FORBIDDEN)
            if user.role == 'client_admin' and requester_role != 'super_admin':
                return Response({'error': 'Only Super Admin can modify an Organization Admin.'}, status=status.HTTP_403_FORBIDDEN)

            if role_name:
                if role_name == 'super_admin' and requester_role != 'super_admin':
                    return Response({'error': 'Only Super Admin can assign the Super Admin role.'}, status=status.HTTP_403_FORBIDDEN)
                if role_name == 'client_admin' and requester_role != 'super_admin':
                    return Response({'error': 'Only Super Admin can assign the Organization Admin role.'}, status=status.HTTP_403_FORBIDDEN)
                if role_name == 'admin' and requester_role not in ('super_admin', 'client_admin', 'admin'):
                    return Response({'error': 'Only Super Admin, Organization Admin, or Admin can assign the Admin role.'}, status=status.HTTP_403_FORBIDDEN)
                
                user.role = role_name
                user.save()

            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.organization_id = organization_id
            profile.site_id = site_id
            profile.department_id = department_id
            if role_name:
                profile.role_name = role_name
            profile.save()

            return Response({
                "success": True,
                "message": "User assigned successfully"
            })
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

class ChangePasswordFirstLoginView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        current_password = request.data.get('current_password')
        new_password = request.data.get('new_password')
        if not new_password:
            return Response({'error': 'New password is required'}, status=status.HTTP_400_BAD_REQUEST)

        if current_password:
            if not user.check_password(current_password):
                return Response({'error': 'Incorrect current password'}, status=status.HTTP_400_BAD_REQUEST)

        print("PASSWORD USED:", new_password)
        user.set_password(new_password)
        user.force_password_change = False
        user.save()

        # Update onboarding status on Vendor side
        from vendors.models import Vendor, AuditLog
        vendor = Vendor.objects.filter(email=user.email).first()
        if vendor:
            vendor.onboarding_status = 'Active'
            vendor.save()
            AuditLog.objects.create(
                action='First Login Completed',
                target_type='vendor',
                target_id=vendor.id,
                actioned_by=user.email,
                comments='First login password change successfully completed.'
            )
        else:
            AuditLog.objects.create(
                action='Password Reset Completed',
                target_type='user',
                target_id=str(user.id),
                actioned_by=user.email,
                comments='Password change completed successfully.'
            )

        serializer = UserSerializer(user)
        return Response({
            'success': True,
            'message': 'Password changed successfully',
            'user': serializer.data
        }, status=status.HTTP_200_OK)


import random
from django.core.cache import cache
from django.core.signing import TimestampSigner, BadSignature, SignatureExpired
from django.conf import settings
from django.core.mail import send_mail
from django.utils.html import strip_tags


class ForgotPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = request.data.get('email', '').strip()
        if not email:
            return Response({'error': 'Email is required'}, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return Response({'error': 'No account registered with this email address.'}, status=status.HTTP_404_NOT_FOUND)

        # Generate 6-digit numeric OTP code
        code = f"{random.randint(100000, 999999)}"
        signer = TimestampSigner(salt='password-reset-salt')
        reset_token = signer.sign(f"{user.email.lower()}:{code}")
        cache.set(f"pwd_reset_{user.email.lower()}", code, timeout=900)

        # Attempt to send branded email
        email_sent = False
        try:
            from utils.email_helper import get_email_base_html
            subject = "FIFC - Password Reset Verification Code"
            content_html = f'''
            <p>Dear {user.name or 'User'},</p>
            <p>We received a request to reset your password for your FIFC Procurement Management portal account.</p>
            <div style="background-color:#F3F4F6;border:1px solid #E5E7EB;border-radius:8px;padding:20px;margin:24px 0;text-align:center;">
              <p style="margin:0 0 8px 0;font-size:12px;color:#6B7280;text-transform:uppercase;letter-spacing:1px;font-weight:700;">Your Verification Code</p>
              <div style="font-size:32px;font-weight:800;letter-spacing:6px;color:#1B365D;">{code}</div>
              <p style="margin:10px 0 0 0;font-size:12px;color:#9CA3AF;">Valid for 15 minutes. Do not share this code with anyone.</p>
            </div>
            <p style="font-size:13px;color:#6B7280;">If you did not request a password reset, you can safely ignore this email.</p>
            '''
            html_message = get_email_base_html(subject, content_html)
            plain_message = strip_tags(html_message)
            send_mail(
                subject=subject,
                message=plain_message,
                from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'FIFC Procurement <gauravkokane420op@gmail.com>'),
                recipient_list=[user.email],
                html_message=html_message,
                fail_silently=False
            )
            email_sent = True
        except Exception as e:
            print(f"PASSWORD RESET EMAIL FAILED: {e}")

        resp_data = {
            'success': True,
            'message': f'Verification code sent to {email}.',
            'reset_token': reset_token,
            'email_sent': email_sent
        }
        if settings.DEBUG or not email_sent:
            resp_data['dev_code'] = code

        return Response(resp_data, status=status.HTTP_200_OK)


class ResetPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        email = request.data.get('email', '').strip()
        code = str(request.data.get('code', '')).strip()
        reset_token = request.data.get('reset_token', '').strip()
        new_password = request.data.get('new_password', '').strip()

        if not email or not code or not new_password:
            return Response({'error': 'Email, verification code, and new password are required.'}, status=status.HTTP_400_BAD_REQUEST)

        if len(new_password) < 6:
            return Response({'error': 'Password must be at least 6 characters long.'}, status=status.HTTP_400_BAD_REQUEST)

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            return Response({'error': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

        is_valid = False
        if reset_token:
            try:
                signer = TimestampSigner(salt='password-reset-salt')
                unsigned = signer.unsign(reset_token, max_age=900)
                token_email, token_code = unsigned.split(':', 1)
                if token_email.lower() == email.lower() and token_code == code:
                    is_valid = True
            except (BadSignature, SignatureExpired, Exception):
                pass

        if not is_valid:
            cached_code = cache.get(f"pwd_reset_{email.lower()}")
            if cached_code and str(cached_code).strip() == code:
                is_valid = True

        if not is_valid:
            return Response({'error': 'Invalid or expired verification code. Please request a new code.'}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(new_password)
        user.force_password_change = False
        user.save()

        cache.delete(f"pwd_reset_{email.lower()}")

        return Response({
            'success': True,
            'message': 'Password has been reset successfully. Please log in with your new password.'
        }, status=status.HTTP_200_OK)
