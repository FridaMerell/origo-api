from django.urls import include, path
from rest_framework.routers import DefaultRouter

from tempus.views.birdnet import BirdnetDeviceViewSet
from tempus.views.checklists import (
    ChecklistItemViewSet,
    ChecklistViewSet,
    ObservationViewSet,
    PublicObservationViewSet,
)
from tempus.views.recordings import RecordingViewSet
from tempus.views.reference import (
    AdministrativeBoundaryViewSet,
    CountryOverviewView,
    GeoAreaViewSet,
    LandCoverByTypeViewSet,
    LandCoverViewSet,
    LocaleViewSet,
    PhenophaseViewSet,
    SourceViewSet,
)
from tempus.views.routes import RouteStopViewSet, RouteViewSet, interesting_spots
from tempus.views.species import (
    PhenogramViewSet,
    SpeciesCategoryViewSet,
    SpeciesFollowViewSet,
    SpeciesViewSet,
)

app_name = "tempus"

router = DefaultRouter()
router.register("birdnet-devices", BirdnetDeviceViewSet, basename="birdnet-device")
router.register("species", SpeciesViewSet, basename="species")
router.register("species-categories", SpeciesCategoryViewSet, basename="species-category")
router.register("species-follows", SpeciesFollowViewSet, basename="species-follow")
router.register("phenophases", PhenophaseViewSet, basename="phenophase")
router.register("sources", SourceViewSet, basename="source")
router.register("geo-areas", GeoAreaViewSet, basename="geo-area")
router.register("land-cover", LandCoverViewSet, basename="land-cover")
router.register("land-cover-by-type", LandCoverByTypeViewSet, basename="land-cover-by-type")
router.register(
    "administrative-boundaries",
    AdministrativeBoundaryViewSet,
    basename="administrative-boundary",
)
router.register("phenograms", PhenogramViewSet, basename="phenogram")
router.register("routes", RouteViewSet, basename="route")
router.register("route-stops", RouteStopViewSet, basename="route-stop")
router.register("checklists", ChecklistViewSet, basename="checklist")
router.register("checklist-items", ChecklistItemViewSet, basename="checklist-item")
router.register("observations", ObservationViewSet, basename="observation")
router.register(
    "all-observations", PublicObservationViewSet, basename="all-observation"
)
router.register("locales", LocaleViewSet, basename='locale')
router.register("recordings", RecordingViewSet, basename="recording")

urlpatterns = [
    path('country-overview/', CountryOverviewView.as_view(), name='country-overview'),
    path('interesting-spots/', interesting_spots, name='interesting-spots'),
    path('', include(router.urls)),
]
