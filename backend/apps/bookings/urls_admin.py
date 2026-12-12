# apps/bookings/urls_admin.py
from django.urls import path

from apps.portal.views_admin import AdminBookingPortalInvitationView

from . import views_admin

app_name = "bookings_admin"

bookings_urlpatterns = [
    path("", views_admin.AdminBookingListCreateView.as_view(), name="booking-list"),
    # Static routes MUST precede <str:lookup>/ or they would be captured by it.
    path("calendar/", views_admin.AdminOccupancyCalendarView.as_view(), name="booking-calendar"),
    path("occupancy-summary/", views_admin.AdminOccupancySummaryView.as_view(), name="occupancy-summary"),
    path("missed/", views_admin.AdminMissedBookingListView.as_view(), name="booking-missed"),
    path("late-arrivals/", views_admin.AdminLateArrivalBookingListView.as_view(), name="booking-late-arrivals"),
    path("<str:lookup>/receipt/", views_admin.AdminBookingReceiptView.as_view(), name="booking-receipt"),
    path("<str:lookup>/", views_admin.AdminBookingDetailView.as_view(), name="booking-detail"),
    path("<str:lookup>/confirm/", views_admin.AdminBookingConfirmView.as_view(), name="booking-confirm"),
    path("<str:lookup>/cancel/", views_admin.AdminBookingCancelView.as_view(), name="booking-cancel"),
    path("<str:lookup>/check-in/", views_admin.AdminBookingCheckInView.as_view(), name="booking-check-in"),
    path("<str:lookup>/check-out/", views_admin.AdminBookingCheckOutView.as_view(), name="booking-check-out"),
    path("<str:lookup>/room-guests/", views_admin.AdminBookingRoomGuestsView.as_view(), name="booking-room-guests"),
    path(
        "<str:lookup>/rooms/<int:assignment_id>/check-in/",
        views_admin.AdminBookingRoomCheckInView.as_view(),
        name="booking-room-check-in",
    ),
    path("<str:lookup>/folio-clearance/", views_admin.AdminBookingFolioClearanceView.as_view(), name="booking-folio-clearance"),
    path("<str:lookup>/portal-invitation/", AdminBookingPortalInvitationView.as_view(), name="booking-portal-invitation"),
    path("<str:lookup>/no-show/", views_admin.AdminBookingNoShowView.as_view(), name="booking-no-show"),
    path("<str:lookup>/rooms/<int:assignment_id>/replacement-options/", views_admin.AdminBookingReplacementRoomsView.as_view(), name="booking-replacement-rooms"),
    path("<str:lookup>/rooms/<int:assignment_id>/cross-type-options/", views_admin.AdminBookingCrossTypeOptionsView.as_view(), name="booking-cross-type-options"),
    path("<str:lookup>/cross-type-preview/", views_admin.AdminBookingCrossTypePreviewView.as_view(), name="booking-cross-type-preview"),
    path("<str:lookup>/cross-type-room/", views_admin.AdminBookingCrossTypeConfirmView.as_view(), name="booking-cross-type-room"),
    path("<str:lookup>/assign-room/", views_admin.AdminBookingAssignRoomView.as_view(), name="booking-assign-room"),
    path("<str:lookup>/reschedule/", views_admin.AdminBookingRescheduleView.as_view(), name="booking-reschedule"),
    path("<str:lookup>/send-receipt/", views_admin.AdminBookingSendReceiptView.as_view(), name="booking-send-receipt"),
    path("<str:lookup>/settle-balance/", views_admin.AdminBookingSettleBalanceView.as_view(), name="booking-settle-balance"),
    # --- Stay extensions ---------------------------------------------------
    # Literal segments MUST stay ahead of the "<str:lookup>/" fallback; they are
    # registered after it in this list but the detail route only matches a
    # single segment, so "X/extend-stay/" is never captured by it.
    path("<str:lookup>/extend-quote/", views_admin.AdminBookingExtensionQuoteView.as_view(), name="booking-extend-quote"),
    path("<str:lookup>/extend-stay/", views_admin.AdminBookingExtensionConfirmView.as_view(), name="booking-extend-stay"),
    path("<str:lookup>/extensions/", views_admin.AdminBookingExtensionHistoryView.as_view(), name="booking-extensions"),
]

guests_urlpatterns = [
    path("", views_admin.AdminGuestListView.as_view(), name="guest-list"),
    path("<int:pk>/", views_admin.AdminGuestDetailView.as_view(), name="guest-detail"),
]
