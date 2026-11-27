from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (BOMViewSet, ManufacturingSettingsView, ProcessTypeViewSet, RollUpView, WhereUsedView,
                    WorkCentreViewSet)

router = DefaultRouter()
router.register(r'work-centres', WorkCentreViewSet, basename='work-centre')
router.register(r'process-types', ProcessTypeViewSet, basename='process-type')
router.register(r'boms', BOMViewSet, basename='bom')

urlpatterns = [
    path('settings/', ManufacturingSettingsView.as_view(), name='manufacturing-settings'),
    path('where-used/<uuid:item_id>/', WhereUsedView.as_view(), name='where-used'),
    path('costing/roll-up/', RollUpView.as_view(), name='cost-roll-up'),
    path('', include(router.urls)),
]
