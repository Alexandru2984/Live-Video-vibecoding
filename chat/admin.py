from django.contrib import admin
from django.utils import timezone
from .account_views import staff_has_permission, staff_login
from .models import ChatRoom, Message, MessageReaction, MessageReport, Poll, PollOption, UserProfile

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
    filter_horizontal = ('members',)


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
    list_display = ('room', 'category', 'reporter', 'created_at', 'resolved_at')
    list_filter = ('category', 'resolved_at')
    readonly_fields = ('room', 'message', 'reporter', 'category', 'details', 'created_at')
    actions = ['resolve_reports']

    def has_add_permission(self, request):
        return False

    @admin.action(description='Mark selected reports as resolved')
    def resolve_reports(self, request, queryset):
        queryset.filter(resolved_at__isnull=True).update(resolved_at=timezone.now())
