from django.http import JsonResponse
from django.urls import path

from catalog.models import Item


def items(request):
    return JsonResponse({"items": list(Item.objects.values("title", "rating"))})


urlpatterns = [path("items/", items, name="items")]
