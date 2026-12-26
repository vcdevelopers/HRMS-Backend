import os
import threading
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from djangorestframework_camel_case.parser import CamelCaseMultiPartParser, CamelCaseFormParser, CamelCaseJSONParser
from django.db.models import Q
from django.core.mail import EmailMultiAlternatives
from django.utils.html import escape
from pathlib import Path
from django.conf import settings
from .models import Announcement, AnnouncementReceipt
from .serializers import AnnouncementSerializer
from employees.models import Employee
from authentication.permissions import DataIsolationMixin, isolate_queryset

class AnnouncementViewSet(DataIsolationMixin, viewsets.ModelViewSet):
    rbac_module = 'Announcements'
    permission_classes = [IsAuthenticated]
    parser_classes = [CamelCaseMultiPartParser, CamelCaseFormParser, CamelCaseJSONParser]
    serializer_class = AnnouncementSerializer

    def _get_employee(self, user):
        if not user or not user.is_authenticated:
            return None
        emp = getattr(user, 'employee_profile', None)
        if not emp:
            if user.email:
                emp = Employee.objects.filter(email__iexact=user.email).first()
            if not emp and user.username:
                emp = Employee.objects.filter(code__iexact=user.username).first()
            if emp and not emp.user:
                try:
                    emp.user = user
                    emp.save(update_fields=['user'])
                except Exception:
                    pass
        return emp

    def _is_site_module_allowed(self):
        user = self.request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        emp = self._get_employee(user)
        dynamic_role = getattr(emp, 'dynamic_role', None) if emp else None

        # Corporate or Region access scope transcends single site module boundaries
        if dynamic_role and dynamic_role.access_scope in ('Corporate', 'Region'):
            return True

        # Users with dynamic management access bypass single site module boundaries
        if self._has_announcement_management_access(emp, user):
            return True

        site = getattr(emp, 'site', None) if emp else None
        if not site:
            from organisation.models import Site
            site = Site.objects.filter(contact_email=user.email).first()
        if not site and emp and emp.enrolled_sites.exists():
            site = emp.enrolled_sites.first()

        if site and site.modules is not None and len(site.modules) > 0:
            mods = [m if isinstance(m, str) else m.get('name', '') for m in site.modules]
            return 'Announcements' in mods
        return True

    def _has_all_entity_access(self, emp, user):
        """
        Dynamically checks whether the user/employee has access across all entities of data.
        Role-agnostic: evaluates dynamic access_scope, cross_department_access, entity-level permissions.
        """
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        if not emp:
            return False

        dynamic_role = getattr(emp, 'dynamic_role', None)
        if dynamic_role:
            scope = str(dynamic_role.access_scope or '').strip().lower()
            if scope in ('corporate', 'region', 'all', 'all entities', 'global'):
                return True
            if dynamic_role.cross_department_access:
                return True
            if dynamic_role.can_manage_users:
                return True
            perms = dynamic_role.permissions or {}
            allowed_ent = perms.get('allowed_entities')
            if allowed_ent == 'all' or (isinstance(allowed_ent, list) and len(allowed_ent) > 1):
                return True
            if perms.get('all_entities') is True:
                return True
            ent_perm = perms.get('Entities') or perms.get('entities') or {}
            if isinstance(ent_perm, dict) and (ent_perm.get('manage') or ent_perm.get('view') in (True, 'all')):
                return True

        return False

    def _has_announcement_management_access(self, emp, user):
        """
        Dynamically checks whether the employee/user has permission to publish announcements.
        Strict requirement: ONLY roles that have access across all entity data are permitted to publish.
        100% role-agnostic and capability-scoped.
        """
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return self._has_all_entity_access(emp, user)

    def get_queryset(self):
        user = self.request.user
        if not user.is_authenticated:
            return Announcement.objects.none()

        emp = self._get_employee(user)

        # 1. System superusers or roles with access to all entities see all announcements
        if user.is_superuser or self._has_all_entity_access(emp, user):
            return Announcement.objects.all()

        # 2. Targeted feed: Returns any announcement targeted to the user, their role, their department, or everyone
        q_filter = Q(created_by=user)

        if emp:
            # Individual employee assignment: ALWAYS visible if targeted
            q_filter |= Q(target_employees=emp, is_active=True)

            # Department assignment:
            if emp.department_id:
                q_filter |= Q(target_departments=emp.department_id, is_active=True)

            # Role assignment: checks dynamic_role and dynamically matches role code/name
            target_role_ids = set()
            if emp.dynamic_role_id:
                target_role_ids.add(emp.dynamic_role_id)
            if emp.role:
                from organisation.models import Role
                matching_roles = Role.objects.filter(
                    Q(code__iexact=emp.role) | Q(name__iexact=emp.role)
                ).values_list('id', flat=True)
                target_role_ids.update(matching_roles)

            if target_role_ids and hasattr(Announcement, 'target_roles'):
                q_filter |= Q(target_roles__in=list(target_role_ids), is_active=True)

            # Everyone audience:
            if emp.entity_id:
                q_filter |= Q(audience_type='EVERYONE', entity_id=emp.entity_id, is_active=True)
                q_filter |= Q(audience_type='EVERYONE', entity__isnull=True, is_active=True)
            else:
                q_filter |= Q(audience_type='EVERYONE', is_active=True)
        else:
            q_filter |= Q(audience_type='EVERYONE', is_active=True)

        return Announcement.objects.filter(q_filter).distinct()

    def perform_create(self, serializer):
        user = self.request.user
        emp = self._get_employee(user)

        if not self._has_announcement_management_access(emp, user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You do not have permission to publish announcements.")

        entity = emp.entity if emp else None
        
        file_obj = self.request.FILES.get('attachment')
        attachment_name = self.request.data.get('attachment_name') or (file_obj.name if file_obj else '')
        
        announcement = serializer.save(
            created_by=user,
            entity=entity,
            attachment_name=attachment_name
        )
        
        # Dispatch in-app notifications and email broadcast
        self._dispatch_announcements(announcement)

    def _dispatch_announcements(self, announcement):
        from employees.models import Notification

        # 1. Resolve target active employees bounded strictly to tenant
        target_employees = set()
        user_for_isolation = announcement.created_by
        if announcement.audience_type == 'EVERYONE':
            if announcement.entity:
                qs = Employee.objects.filter(entity=announcement.entity, status='Active')
            else:
                qs = Employee.objects.filter(status='Active')
            if user_for_isolation:
                qs = isolate_queryset(qs, user_for_isolation)
            target_employees.update(qs)
        elif announcement.audience_type == 'ROLE' and hasattr(announcement, 'target_roles'):
            roles = announcement.target_roles.all()
            qs = Employee.objects.filter(dynamic_role__in=roles, status='Active')
            if user_for_isolation:
                qs = isolate_queryset(qs, user_for_isolation)
            target_employees.update(qs)
        elif announcement.audience_type == 'DEPARTMENT':
            depts = announcement.target_departments.all()
            qs = Employee.objects.filter(department__in=depts, status='Active')
            if user_for_isolation:
                qs = isolate_queryset(qs, user_for_isolation)
            target_employees.update(qs)
        elif announcement.audience_type == 'INDIVIDUAL':
            qs = announcement.target_employees.filter(status='Active')
            if user_for_isolation:
                qs = isolate_queryset(qs, user_for_isolation)
            target_employees.update(qs)

        # Also include the creator in notification feed if they are an active employee
        creator_emp = self._get_employee(announcement.created_by) if announcement.created_by else None
        if creator_emp and creator_emp.status == 'Active':
            target_employees.add(creator_emp)

        # 2. Synchronously create In-App Notifications
        try:
            notifs = []
            for emp in target_employees:
                notifs.append(
                    Notification(
                        recipient=emp,
                        title=f"Announcement: {announcement.title}",
                        message=announcement.content[:180],
                        is_read=False
                    )
                )
            if notifs:
                Notification.objects.bulk_create(notifs, ignore_conflicts=True)
        except Exception as ex:
            print(f"[Announcement In-App Notification Error] {ex}")

        # 3. Asynchronously dispatch Email broadcast
        def _send_email():
            try:
                recipients = set()
                for e in target_employees:
                    if e.email:
                        recipients.add(e.email)

                if not recipients:
                    return

                def _resolve_portal_url():
                    env_file = Path(settings.BASE_DIR) / ".env"
                    if env_file.exists():
                        try:
                            with open(env_file, encoding="utf-8") as fh:
                                for raw_line in fh:
                                    line = raw_line.strip()
                                    if line and not line.startswith("#") and "=" in line:
                                        k, v = line.split("=", 1)
                                        if k.strip() == "HRMS_PORTAL_URL":
                                            val = v.strip().strip('"').strip("'")
                                            if val:
                                                return val.rstrip("/")
                        except Exception:
                            pass
                    env_val = (os.getenv("HRMS_PORTAL_URL") or "").strip()
                    if env_val:
                        return env_val.rstrip("/")
                    cfg_val = (getattr(settings, "HRMS_PORTAL_URL", "") or "").strip()
                    return cfg_val.rstrip("/") if cfg_val else ""

                portal_url = _resolve_portal_url()
                subject = announcement.title
                has_attachment = bool(announcement.attachment)
                org_label = (
                    announcement.entity.name
                    if announcement.entity
                    else (
                        creator_emp.site.name
                        if (creator_emp and getattr(creator_emp, "site", None))
                        else "Organization Team"
                    )
                )

                safe_org = escape(org_label)
                safe_title = escape(announcement.title or "")
                safe_content_html = "<br/>".join(
                    escape(announcement.content or "").splitlines()
                )
                safe_url = escape(portal_url)

                priority_val = (announcement.priority or "Normal").strip().lower()
                if priority_val == "urgent":
                    accent_color = "#dc2626"
                    header_bg = "linear-gradient(135deg, #7f1d1d 0%, #b91c1c 60%, #dc2626 100%)"
                    header_fallback = "#991b1b"
                    soft_bg = "#fef2f2"
                elif priority_val == "important":
                    accent_color = "#d97706"
                    header_bg = "linear-gradient(135deg, #78350f 0%, #b45309 60%, #d97706 100%)"
                    header_fallback = "#92400e"
                    soft_bg = "#fffbeb"
                else:
                    accent_color = "#2563eb"
                    header_bg = "linear-gradient(135deg, #0f172a 0%, #1e3a8a 55%, #2563eb 100%)"
                    header_fallback = "#1e3a8a"
                    soft_bg = "#f8fafc"

                attachment_chip_html = (
                    '<div style="margin-top:18px;display:inline-block;padding:7px 14px;border-radius:999px;background-color:#eff6ff;border:1px solid #bfdbfe;color:#1d4ed8;font-size:12px;font-weight:600;">&#128206; Attachment available on the portal</div>'
                    if has_attachment
                    else ""
                )

                cta_html = (
                    f'''
                    <div style="margin-top:28px;text-align:center;">
                      <a href="{safe_url}" target="_blank" rel="noopener noreferrer"
                         style="display:inline-block;background:{header_fallback};background-image:{header_bg};color:#ffffff;text-decoration:none;font-size:14px;font-weight:600;padding:13px 30px;border-radius:10px;letter-spacing:0.2px;box-shadow:0 4px 14px rgba(37,99,235,0.28);">
                        View on Portal &rarr;
                      </a>
                    </div>
                    '''
                    if portal_url
                    else ""
                )

                footer_link_html = (
                    f'<p style="margin:6px 0 0;font-size:12px;"><a href="{safe_url}" target="_blank" rel="noopener noreferrer" style="color:#2563eb;text-decoration:none;">{safe_url}</a></p>'
                    if portal_url
                    else ""
                )

                html_body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
</head>
<body style="margin:0;padding:0;background-color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif;color:#0f172a;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#f1f5f9;padding:32px 16px;">
    <tr>
      <td align="center">
        <table role="presentation" width="640" cellspacing="0" cellpadding="0" style="max-width:640px;width:100%;background-color:#ffffff;border-radius:18px;overflow:hidden;border:1px solid #e2e8f0;box-shadow:0 12px 32px rgba(15,23,42,0.08);">
          <tr>
            <td style="background-color:{header_fallback};background-image:{header_bg};padding:28px 34px;color:#ffffff;">
              <div style="font-size:12px;font-weight:600;letter-spacing:1.4px;text-transform:uppercase;color:rgba(255,255,255,0.78);margin-bottom:8px;">
                {safe_org}
              </div>
              <h1 style="margin:0;font-size:24px;line-height:1.3;font-weight:700;color:#ffffff;letter-spacing:-0.3px;">
                {safe_title}
              </h1>
            </td>
          </tr>
          <tr>
            <td style="padding:32px 34px 28px;">
              <p style="margin:0 0 18px;font-size:15px;line-height:1.6;color:#475569;">
                Hello Team,
              </p>
              <div style="background-color:{soft_bg};border-left:4px solid {accent_color};border-radius:10px;padding:20px 22px;font-size:15px;line-height:1.75;color:#1e293b;">
                {safe_content_html}
              </div>
              {attachment_chip_html}
              {cta_html}
            </td>
          </tr>
          <tr>
            <td style="padding:20px 34px 26px;background-color:#f8fafc;border-top:1px solid #e2e8f0;">
              <p style="margin:0;font-size:13px;line-height:1.6;color:#64748b;">
                Warm regards,<br/>
                <strong style="color:#0f172a;">{safe_org}</strong>
              </p>
              {footer_link_html}
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

                plain_lines = [
                    "Hello Team,",
                    "",
                    announcement.title or "",
                    "",
                    announcement.content or "",
                ]
                if portal_url:
                    plain_lines.extend(["", portal_url])
                plain_lines.extend(["", "Warm regards,", org_label])
                body = "\n".join(plain_lines)

                sender = getattr(settings, 'DEFAULT_FROM_EMAIL', None) or getattr(settings, 'EMAIL_HOST_USER', None) or 'noreply@hrms.local'
                msg = EmailMultiAlternatives(
                    subject=subject,
                    body=body,
                    from_email=sender,
                    to=[sender],
                    bcc=list(recipients),
                )
                msg.attach_alternative(html_body, "text/html")
                msg.send(fail_silently=True)
            except Exception as ex:
                print(f"[Announcement Email Error] {ex}")

        t = threading.Thread(target=_send_email, daemon=True)
        t.start()

    @action(detail=True, methods=['POST'], url_path='mark_read')
    def mark_read(self, request, pk=None):
        announcement = self.get_object()
        emp = self._get_employee(request.user)
        if not emp:
            return Response({"error": "No employee profile found."}, status=status.HTTP_400_BAD_REQUEST)
            
        receipt, created = AnnouncementReceipt.objects.get_or_create(
            announcement=announcement,
            employee=emp
        )
        return Response({"success": True, "read_at": receipt.read_at})
