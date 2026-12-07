"""Tempus' request/response serializers, grouped by feature area.

The re-exports preserve the established ``tempus.serializers`` import path
for views and tests.
"""

from .birdnet import BirdnetDetectionSerializer, BirdnetDeviceSerializer, BirdnetMatchedSpeciesSerializer
from .checklists import (
    ChecklistItemSerializer,
    ChecklistRegisterItemSerializer,
    ChecklistSerializer,
    ObservationSerializer,
    PublicObservationSerializer,
)
from .geography import GeoAreaSerializer
from .recordings import RecordingSerializer
from .reference import PhenophaseSerializer, SourceSerializer
from .routes import (
    RouteSerializer,
    RouteStopSerializer,
    RouteSuggestionRunSerializer,
    InterestingSpotsQuerySerializer,
    SuggestedStopsQuerySerializer,
)
from .species import (
    GeneratePhenogramsSerializer,
    PhenogramQuerySerializer,
    SpeciesExtendedQuerySerializer,
    PhenogramSerializer,
    RegisterSpeciesBatchSerializer,
    RegisterSpeciesSerializer,
    SeasonalLandscapesQuerySerializer,
    SeasonalOverviewQuerySerializer,
    SeasonalOverviewSerializer,
    SpeciesCategoryListSerializer,
    SpeciesCategoryMembershipSerializer,
    SpeciesCategorySerializer,
    SpeciesChecklistImportSerializer,
    SpeciesFollowSerializer,
    SpeciesReferenceField,
    SpeciesResolveRequestSerializer,
    SpeciesResyncSerializer,
    SpeciesSearchSerializer,
    SpeciesSeasonLookupRequestSerializer,
    SpeciesSerializer,
)

__all__ = [
    "BirdnetDetectionSerializer",
    "BirdnetDeviceSerializer",
    "BirdnetMatchedSpeciesSerializer",
    "ChecklistItemSerializer",
    "ChecklistRegisterItemSerializer",
    "ChecklistSerializer",
    "GeneratePhenogramsSerializer",
    "GeoAreaSerializer",
    "ObservationSerializer",
    "PhenogramQuerySerializer",
    "SpeciesExtendedQuerySerializer",
    "PhenogramSerializer",
    "PhenophaseSerializer",
    "PublicObservationSerializer",
    "RecordingSerializer",
    "RegisterSpeciesBatchSerializer",
    "RegisterSpeciesSerializer",
    "RouteSerializer",
    "RouteStopSerializer",
    "RouteSuggestionRunSerializer",
    "InterestingSpotsQuerySerializer",
    "SeasonalLandscapesQuerySerializer",
    "SeasonalOverviewQuerySerializer",
    "SeasonalOverviewSerializer",
    "SourceSerializer",
    "SpeciesCategoryListSerializer",
    "SpeciesCategoryMembershipSerializer",
    "SpeciesCategorySerializer",
    "SpeciesChecklistImportSerializer",
    "SpeciesFollowSerializer",
    "SpeciesReferenceField",
    "SpeciesResolveRequestSerializer",
    "SpeciesResyncSerializer",
    "SpeciesSearchSerializer",
    "SpeciesSeasonLookupRequestSerializer",
    "SpeciesSerializer",
    "SuggestedStopsQuerySerializer",
]
