"""
URL configuration for origo project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.urls import include, path

from origo.admin import site
from origo.files import StoredFileView
from origo.views import (
    HeritagePhotosView,
    HeritageSitesView,
    HeritageSiteView,
    HistoricalMapSheetView,
    HistoricalOrthophotoLayersView,
    HistoricalSheetStatusView,
    HistoricalSheetTileView,
    HistoricalOrthophotoTileView,
    LegendParishesView,
    ManorsView,
    RuneImagesView,
    HistoricalPlacesView,
    HistoricalPlaceView,
    PlaceFolkloreView,
)
from tempus.views import BirdnetDetectionIngestView, BirdnetDetectionStreamView

urlpatterns = [
    path('admin/', site.urls),
    path('api/accounts/', include('accounts.urls')),
    path('api/flux/', include('flux.urls')),
    path('api/opus/', include('opus.urls')),
    path('api/verso/', include('verso.urls')),
    path('api/apsis/', include('apsis.urls')),
    path('api/tempus/', include('tempus.urls')),
    path('api/caelus/', include('caelus.urls')),
    path('api/sigishund/', include('sigishund.urls')),
    path('api/geodata/', include('geodata.urls')),
    path('api/files/<path:key>', StoredFileView.as_view(), name='stored-file'),
    path('api/birdnet/detections', BirdnetDetectionIngestView.as_view(), name='birdnet-detections'),
    path('api/birdnet/detections/stream', BirdnetDetectionStreamView.as_view(), name='birdnet-detection-stream'),
    path('api/historical-maps/places/', HistoricalPlacesView.as_view(), name='historical-places'),
    path('api/historical-maps/places/<str:place_id>/', HistoricalPlaceView.as_view(), name='historical-place'),
    path('api/historical-maps/sheets/<str:image_id>/', HistoricalMapSheetView.as_view(), name='historical-map-sheet'),
    path(
        'api/historical-maps/orthophoto/layers/',
        HistoricalOrthophotoLayersView.as_view(),
        name='historical-orthophoto-layers',
    ),
    path(
        'api/historical-maps/orthophoto/<slug:layer>/<int:z>/<int:x>/<int:y>.jpg',
        HistoricalOrthophotoTileView.as_view(),
        name='historical-orthophoto-tile',
    ),
    path(
        'api/historical-maps/series/<slug:series>/status/',
        HistoricalSheetStatusView.as_view(),
        name='historical-sheet-status',
    ),
    path(
        'api/historical-maps/series/<slug:series>/<int:z>/<int:x>/<int:y>.webp',
        HistoricalSheetTileView.as_view(),
        name='historical-sheet-tile',
    ),
    path('api/heritage-sites/', HeritageSitesView.as_view(), name='heritage-sites'),
    path('api/heritage-photos/', HeritagePhotosView.as_view(), name='heritage-photos'),
    path('api/place-folklore/', PlaceFolkloreView.as_view(), name='place-folklore'),
    path('api/manors/', ManorsView.as_view(), name='manors'),
    path('api/legend-parishes/', LegendParishesView.as_view(), name='legend-parishes'),
    path('api/rune-images/<str:inscription_id>/', RuneImagesView.as_view(), name='rune-images'),
    path('api/heritage-sites/<str:kind>/<str:key>/', HeritageSiteView.as_view(), name='heritage-site'),
]
