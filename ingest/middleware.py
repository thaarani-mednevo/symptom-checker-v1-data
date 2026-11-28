from django.contrib.auth.views import redirect_to_login

# login illaama open-a irukka vendiya paths (API-ku sondha X-API-Key irukku, admin-ku sondha login irukku)
OPEN = ("/login/", "/admin/", "/api/", "/static/")


class LoginRequiredMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.user.is_authenticated and not request.path.startswith(OPEN):
            return redirect_to_login(request.get_full_path())
        return self.get_response(request)