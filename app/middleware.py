from django.utils import timezone
from django.contrib.auth import logout
from django.shortcuts import redirect
from django.urls import reverse
from django.conf import settings
from datetime import timedelta
import time


class SessionTimeoutMiddleware:
    """
    Middleware to handle session timeout and provide warnings to users.
    """
    
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            # Get the current time
            current_time = time.time()
            
            # Check if this is the first request in this session
            if 'last_activity' not in request.session:
                request.session['last_activity'] = current_time
            
            # Calculate time since last activity
            last_activity = request.session.get('last_activity', current_time)
            time_since_last_activity = current_time - last_activity
            
            # Get session timeout from settings (default to 1 hour)
            session_timeout = getattr(settings, 'SESSION_COOKIE_AGE', 3600)
            # Warning threshold (seconds before expiry) - default to 5 minutes or a half of session
            warning_threshold = getattr(settings, 'SESSION_WARNING_SECONDS', None)
            if warning_threshold is None:
                # default to half of session timeout or 300 seconds whichever is smaller
                warning_threshold = min(300, int(session_timeout / 2))

            # Check if session has expired
            if time_since_last_activity > session_timeout:
                # Log out the user
                logout(request)
                # Redirect to login page with timeout message
                return redirect(f"{reverse('login')}?timeout=1")
            
            # Update last activity time. The header bell and the sales queues
            # refresh themselves: that is not the person being active, so it
            # must not keep an idle session alive.
            background = (request.path == reverse('notification_feed')
                          or request.headers.get('X-Background-Refresh') == '1')
            if not background:
                request.session['last_activity'] = current_time
            
            # Add timeout warning if within the configured warning threshold
            seconds_left = int(session_timeout - time_since_last_activity)
            if seconds_left <= warning_threshold:
                request.session['timeout_warning'] = True
                request.session['session_seconds_left'] = seconds_left
            else:
                request.session.pop('timeout_warning', None)
                request.session.pop('session_seconds_left', None)

        response = self.get_response(request)
        return response


class InactivityTimeoutMiddleware:
    """
    Alternative middleware that tracks user inactivity more precisely.
    """
    
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            now = timezone.now()
            
            # Get last activity from session
            last_activity_str = request.session.get('last_activity_time')
            
            if last_activity_str:
                # Convert string back to datetime
                from django.utils.dateparse import parse_datetime
                last_activity = parse_datetime(last_activity_str)
                
                # Calculate inactivity duration
                if last_activity:
                    inactive_duration = now - last_activity
                    max_inactive_time = timedelta(seconds=getattr(settings, 'SESSION_COOKIE_AGE', 300))
                    
                    # Check if user has been inactive too long
                    if inactive_duration > max_inactive_time:
                        logout(request)
                        return redirect(f"{reverse('login')}?timeout=1")
            
            # Update last activity time
            request.session['last_activity_time'] = now.isoformat()

        response = self.get_response(request)
        return response


class ModuleAccessMiddleware:
    """
    Enforce role module access on the server, using the same URL map the
    sidebar uses to hide links (app.utils.module_mapping.MENU_MODULE_MAP).

    Before this, roles only hid menu links: any logged-in user could open
    any page by typing its URL (e.g. a Sales Person assigning themselves
    the Admin role). Superusers, anonymous users (left to login_required),
    Django admin (guarded by is_staff) and URLs not in the map pass through.
    The dashboard is always reachable: it is where login lands, and it only
    shows the dashboards the user's roles allow.
    """
    ALWAYS_OPEN = {'index_page'}

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated or user.is_superuser:
            return None
        match = request.resolver_match
        if (not match or not match.url_name or match.namespace == 'admin'
                or match.url_name in self.ALWAYS_OPEN):
            return None
        from app.utils.module_mapping import user_has_url_access
        if user_has_url_access(user, match.url_name):
            return None
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied('Your role does not include access to this page.')


class FinanceControlsMiddleware:
    """Records the signed-in user for the audit trail, and turns a change refused by the
    closing date (app/services/controls.PeriodLocked) into a message instead of an error page."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from app.services.controls import set_current_user
        set_current_user(getattr(request, 'user', None))
        try:
            return self.get_response(request)
        finally:
            set_current_user(None)

    def process_exception(self, request, exception):
        from django.contrib import messages
        from django.http import JsonResponse
        from app.services.controls import PeriodLocked
        if not isinstance(exception, PeriodLocked):
            return None
        text = ' '.join(exception.messages)
        wants_json = (request.headers.get('x-requested-with') == 'XMLHttpRequest'
                      or 'application/json' in request.headers.get('accept', '')
                      or 'application/json' in (request.content_type or ''))
        if wants_json:
            return JsonResponse({'success': False, 'error': text, 'message': text}, status=400)
        messages.error(request, text)
        return redirect(request.META.get('HTTP_REFERER') or '/')


class NoCacheWhenSignedInMiddleware:
    """
    Pages shown to a signed-in user are not kept in the browser's cache, so
    after logging out the Back button can't bring them back up: the browser
    asks the server again and is sent to the login page.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        user = getattr(request, 'user', None)
        if (user is not None and user.is_authenticated
                and response.get('Content-Type', '').startswith('text/html')
                and not response.has_header('Cache-Control')):
            from django.utils.cache import add_never_cache_headers
            add_never_cache_headers(response)                       # no-cache, no-store, must-revalidate, private
        return response
