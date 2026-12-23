from django.contrib import admin
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from .account_views import staff_has_permission, staff_login
from .models import (
    ChatRoom, Message, MessageReaction, MessageReport, ModerationEntry, Poll, PollOption,
    RoomSanction, UserProfile,
)

# One login path: a separate admin form would bypass the second factor and its limits.
admin.site.login = staff_login
admin.site.has_permission = staff_has_permission


@admin.register(ChatRoom)
class ChatRoomAdmin(admin.ModelAdmin):
    list_display = (
        'name', 'description', 'topic', 'owner', 'is_private', 'invite_version', 'created_at',
    )
    list_filter = ('is_private', 'created_at')
    search_fields = ('name', 'description', 'topic', 'owner__username')
    readonly_fields = ('created_at', 'dm_user_low', 'dm_user_high')
    filter_horizontal = ('members', 'moderators')


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ('user', 'room', 'content_preview', 'is_pinned', 'edited_at', 'timestamp')
    list_filter = ('room', 'is_pinned', 'timestamp', 'user')
    search_fields = ('content', 'user__username', 'room__name')
    readonly_fields = ('timestamp', 'edited_at')

    def content_preview(self, obj):
        return obj.content[:50] + '...' if len(obj.content) > 50 else obj.content
    content_preview.short_description = 'Conținut'


@admin.register(MessageReaction)
class MessageReactionAdmin(admin.ModelAdmin):
    list_display = ('user', 'emoji', 'message', 'created_at')
    list_filter = ('emoji', 'created_at')
    search_fields = ('user__username', 'message__content')
    readonly_fields = ('created_at',)


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'status_emoji', 'status_text', 'avatar_color', 'updated_at')
    search_fields = ('user__username', 'bio', 'status_text')


class PollOptionInline(admin.TabularInline):
    model = PollOption
    extra = 0


@admin.register(Poll)
class PollAdmin(admin.ModelAdmin):
    list_display = ('question', 'room', 'creator', 'is_closed', 'created_at')
    list_filter = ('is_closed', 'room')
    search_fields = ('question', 'creator__username', 'room__name')
    inlines = [PollOptionInline]


@admin.register(MessageReport)
class MessageReportAdmin(admin.ModelAdmin):
    list_display = (
        'room_name', 'category', 'reported_username', 'reporter', 'created_at', 'resolved_at',
    )
    list_filter = ('category', 'resolved_at')
    search_fields = ('reported_username', 'room_name', 'message_text')
    readonly_fields = (
        'room', 'room_name', 'message', 'message_text', 'reported_user', 'reported_username',
        'reporter', 'category', 'details', 'evidence', 'created_at',
    )
    exclude = ('attachment_key',)
    actions = ['resolve_reports']

    def has_add_permission(self, request):
        return False

    @admin.display(description='Fișier raportat')
    def evidence(self, report):
        if not report.attachment_key:
            return '-'
        return format_html('<a href="{}">Deschide fișierul</a>',
                           reverse('chat:report_evidence', args=[report.pk]))

    @admin.action(description='Mark selected reports as resolved')
    def resolve_reports(self, request, queryset):
        queryset.filter(resolved_at__isnull=True).update(resolved_at=timezone.now())


@admin.register(RoomSanction)
class RoomSanctionAdmin(admin.ModelAdmin):
    list_display = ('room', 'user', 'kind', 'until', 'created_by', 'created_at')
    list_filter = ('kind',)
    search_fields = ('room__name', 'user__username')
    raw_id_fields = ('room', 'user', 'created_by')


@admin.register(ModerationEntry)
class ModerationEntryAdmin(admin.ModelAdmin):
    list_display = ('room', 'actor', 'summary', 'created_at')
    search_fields = ('room__name', 'actor__username', 'summary')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
