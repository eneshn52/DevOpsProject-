import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.core.validators import MinValueValidator, MaxValueValidator

from .task_weights import TASK_WEIGHTS, capability_weights_for


# ==========================================
# 1. AI Infrastructure & Capabilities
# ==========================================

class CapabilityMetric(models.Model):
    name = models.CharField(max_length=100, unique=True)

    def __str__(self):
        """Return a readable label for this database record."""
        return self.name


class AIModel(models.Model):
    ollama_name = models.CharField(max_length=100, unique=True, default='qwen2.5:3b', help_text="Ollama model identifier, e.g. 'qwen2.5:3b'")
    family = models.CharField(max_length=100, blank=True, default='', help_text="Model family, e.g. 'qwen', 'llama'")
    size_b = models.FloatField(null=True, blank=True, help_text="Parameter size in billions (e.g. 3.0, 7.0)")
    quantization = models.CharField(max_length=50, blank=True, help_text="Quantization level, e.g. 'Q4_K_M'")
    max_context = models.PositiveIntegerField(null=True, blank=True, help_text="Maximum context window tokens")

    def __str__(self):
        """Return a readable label for this database record."""
        return f"{self.ollama_name} ({self.family or 'general'})"


# Alias for backward compatibility with previous code imports
AiModel = AIModel


class Agent(models.Model):
    ROLE_CHOICES = [(value, value.title()) for value in (
        'MASTER', 'GENERAL', 'FRONTEND', 'BACKEND', 'DATABASE', 'TESTING', 'REVIEW', 'INTEGRATION'
    )]
    STATUS_CHOICES = [
        ('IDLE', 'Idle'),
        ('BUSY', 'Busy'),
        ('OFFLINE', 'Offline'),
    ]

    name = models.CharField(max_length=100)
    machine = models.CharField(max_length=100, blank=True, default='')
    ai_model = models.ForeignKey(AIModel, on_delete=models.SET_NULL, null=True, blank=True, related_name='agents', db_column='ai_model_id')
    context_window = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='IDLE')
    last_heartbeat = models.DateTimeField(null=True, blank=True)
    registered_at = models.DateTimeField(default=timezone.now)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='GENERAL')
    api_connection = models.ForeignKey('APIConnection', on_delete=models.SET_NULL, null=True, blank=True, related_name='agents')
    current_task = models.ForeignKey('Task', on_delete=models.SET_NULL, null=True, blank=True, related_name='reporting_agents', help_text="Task the worker reported in its latest heartbeat")
    hardware = models.JSONField(default=dict, blank=True, help_text="FR-4: what the worker reported about its computer when it registered")

    class Meta:
        constraints = [models.UniqueConstraint(fields=['role'], condition=models.Q(role='MASTER'), name='workspace_single_master')]

    @staticmethod
    def heartbeat_cutoff(now=None):
        """Return the heartbeat time at which an agent stops counting as online."""
        return (now or timezone.now()) - timedelta(seconds=settings.AGENT_HEARTBEAT_TIMEOUT)

    @classmethod
    def mark_stale(cls, now=None):
        """Mark specialists offline when their last heartbeat is older than the timeout."""
        cutoff = cls.heartbeat_cutoff(now)
        stale = models.Q(last_heartbeat__lte=cutoff) | models.Q(last_heartbeat__isnull=True)
        return (cls.objects.exclude(role='MASTER').exclude(status='OFFLINE').filter(stale)
                .update(status='OFFLINE', current_task=None))

    def is_online(self, now=None):
        """Report online at read time: a heartbeat less than the timeout ago, unless the worker signed off."""
        return self.status != 'OFFLINE' and self.last_heartbeat is not None and self.last_heartbeat > self.heartbeat_cutoff(now)

    def seconds_since_heartbeat(self, now=None):
        """Return whole seconds since the last heartbeat, or None when none was received."""
        if self.last_heartbeat is None:
            return None
        return max(0, int(((now or timezone.now()) - self.last_heartbeat).total_seconds()))

    def __str__(self):
        """Return a readable label for this database record."""
        return f"{self.name} [{self.status}]"


class AgentCapabilityScore(models.Model):
    agent = models.ForeignKey(Agent, on_delete=models.CASCADE, related_name='capability_scores', db_column='agent_id')
    metric = models.ForeignKey(CapabilityMetric, on_delete=models.CASCADE, related_name='agent_scores', db_column='metric_id')
    score = models.FloatField(
        validators=[MinValueValidator(0.0), MaxValueValidator(100.0)],
        help_text="Score between 0 and 100"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('agent', 'metric')

    def __str__(self):
        """Return a readable label for this database record."""
        return f"{self.agent.name} - {self.metric.name}: {self.score}"


# ==========================================
# 2. Project & Chat System
# ==========================================

class Project(models.Model):
    STATUS_CHOICES = [
        ('PLANNING', 'Planning'),
        ('IN_PROGRESS', 'In Progress'),
        ('PAUSED', 'Paused'),        # FR-30: running tasks finish, nothing new starts
        ('COMPLETED', 'Completed'),
        ('FAILED', 'Failed'),
        ('CANCELLED', 'Cancelled'),  # FR-30: final; see ProjectControlEvent for who and how
    ]
    STOPPED_STATUSES = ('PAUSED', 'CANCELLED')

    name = models.CharField(max_length=200)
    requirements_text = models.TextField(blank=True)
    spec_summary = models.TextField(blank=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='PLANNING')
    git_branch = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    archived_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        """Return a readable label for this database record."""
        return self.name


class ChatMessage(models.Model):
    SENDER_CHOICES = [
        ('user', 'User'),
        ('master', 'Master'),
    ]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, null=True, blank=True, related_name='chat_messages', db_column='project_id')
    sender = models.CharField(max_length=20, choices=SENDER_CHOICES, default='user')
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    conversation = models.ForeignKey('Conversation', on_delete=models.SET_NULL, null=True, blank=True, related_name='messages')
    model_name = models.CharField(max_length=100, blank=True)
    agent_name = models.CharField(max_length=100, blank=True)
    is_error = models.BooleanField(default=False)

    def __str__(self):
        """Return a readable label for this database record."""
        project_name = self.project.name if self.project else "General"
        return f"[{project_name}] {self.sender}: {self.body[:40]}"


class APIConnection(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    url = models.URLField(max_length=500)
    api_key = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        """Return a readable label for this database record."""
        return self.name


class Workspace(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    name = models.CharField(max_length=100, default='DevOpsProject-')


class Conversation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='conversations')
    title = models.CharField(max_length=200, default='New chat')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [models.Index(fields=['project', 'deleted_at', '-updated_at'], name='workspace_chat_list')]


class ChatRequest(models.Model):
    STATUS_CHOICES = [('PROCESSING', 'Processing'), ('COMPLETED', 'Completed'), ('FAILED', 'Failed')]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='requests')
    user_message = models.OneToOneField(ChatMessage, on_delete=models.CASCADE, related_name='request_as_user')
    reply = models.OneToOneField(ChatMessage, on_delete=models.SET_NULL, null=True, blank=True, related_name='request_as_reply')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PROCESSING')
    model_name = models.CharField(max_length=100)
    agent_name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['conversation', 'status'], name='workspace_chat_pending')]


class WorkspaceImport(models.Model):
    id = models.UUIDField(primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True)
    summary = models.JSONField(default=dict)


# ==========================================
# 3. Tasks & Dependencies
# ==========================================

class TaskPlan(models.Model):
    STATUS_CHOICES = [('GENERATING', 'Generating'), ('READY', 'Saved'), ('FAILED', 'Failed')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='task_plans')
    request_text = models.TextField()
    project_context = models.JSONField(default=dict)
    title = models.CharField(max_length=200, blank=True)
    summary = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='GENERATING')
    model_name = models.CharField(max_length=100)
    agent_name = models.CharField(max_length=100)
    error = models.TextField(blank=True)
    error_code = models.CharField(max_length=50, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['project', '-created_at'], name='task_plan_project_history')]

    def __str__(self):
        """Identify a saved or generating task plan in the admin."""
        return self.title or self.request_text[:80]


class Task(models.Model):
    TYPE_CHOICES = [(value, value.title()) for value in TASK_WEIGHTS]
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('ASSIGNED', 'Assigned'),
        ('IN_PROGRESS', 'In Progress'),
        ('COMPLETED', 'Completed'),
        ('FAILED', 'Failed'),
        ('CANCELLED', 'Cancelled'),  # FR-30: the user cancelled the project before this task finished
    ]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, null=True, blank=True, related_name='tasks', db_column='project_id')
    plan = models.ForeignKey(TaskPlan, on_delete=models.CASCADE, null=True, blank=True, related_name='tasks')
    docs_run = models.ForeignKey('DocsRun', on_delete=models.CASCADE, null=True, blank=True, related_name='tasks',
                                 help_text="FR-29: set on documentation tasks the master created itself")
    plan_key = models.CharField(max_length=64, blank=True)
    required_capabilities = models.JSONField(default=list, blank=True)
    capability_weights = models.JSONField(default=dict, blank=True, editable=False)
    worker_context = models.TextField(blank=True, default='', help_text="Additional context selected specifically for this task")
    expected_output = models.TextField(blank=True)
    acceptance_criteria = models.JSONField(default=list, blank=True)
    assigned_agent = models.ForeignKey(
        Agent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_tasks',
        db_column='assigned_agent_id'
    )
    manual_agent = models.ForeignKey(
        Agent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pinned_tasks',
    )
    type = models.CharField(max_length=50, choices=TYPE_CHOICES, default='GENERAL', help_text="e.g. FRONTEND, BACKEND, DATABASE, TESTING, INTEGRATION")
    title = models.CharField(max_length=200)
    instructions = models.TextField(blank=True)
    test_cases = models.JSONField(null=True, blank=True)
    test_result = models.JSONField(null=True, blank=True)
    weights = models.FloatField(default=1.0)  # Legacy complexity scalar, separate from capability weights.
    est_tokens = models.PositiveIntegerField(null=True, blank=True)
    max_tokens = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default='PENDING')
    attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['plan', 'plan_key'], name='task_unique_plan_key')]

    def clean(self):
        """Keep a planned task in the same project as its plan."""
        super().clean()
        if self.plan_id and self.project_id != self.plan.project_id:
            raise ValidationError({'project': 'A task must belong to the same project as its plan.'})

    def save(self, *args, **kwargs):
        """Assign capability weights on creation/full saves and when the task type is saved."""
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            update_fields = set(update_fields)
            kwargs['update_fields'] = update_fields
        if update_fields is None or {'type', 'capability_weights'} & update_fields:
            self.capability_weights = capability_weights_for(self.type)
            if update_fields is not None:
                kwargs['update_fields'] = update_fields | {'capability_weights'}
        return super().save(*args, **kwargs)

    def __str__(self):
        """Return a readable label for this database record."""
        return f"[{self.type}] {self.title} ({self.status})"


class TaskDependency(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='dependencies', db_column='task_id')
    depends_on = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='dependent_tasks', db_column='depends_on_id')

    class Meta:
        unique_together = ('task', 'depends_on')

    def clean(self):
        """Reject self, cross-project, cross-plan, and circular dependency edits."""
        super().clean()
        if not self.task_id or not self.depends_on_id:
            return
        if self.task_id == self.depends_on_id:
            raise ValidationError('A task cannot depend on itself.')
        if self.task.project_id != self.depends_on.project_id or self.task.plan_id != self.depends_on.plan_id:
            raise ValidationError('Dependencies must belong to the same project and plan.')
        pending, visited = {self.depends_on_id}, set()
        while pending:
            if self.task_id in pending:
                raise ValidationError('Dependencies cannot form a cycle.')
            visited.update(pending)
            pending = set(TaskDependency.objects.filter(task_id__in=pending).exclude(pk=self.pk)
                          .values_list('depends_on_id', flat=True)) - visited

    def __str__(self):
        """Return a readable label for this database record."""
        return f"{self.task.title} -> depends on -> {self.depends_on.title}"


class TaskAssignmentEvent(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='assignment_events')
    actor = models.CharField(max_length=150)
    previous_agent = models.ForeignKey(
        Agent, on_delete=models.SET_NULL, null=True, blank=True, related_name='previous_assignment_events')
    new_agent = models.ForeignKey(
        Agent, on_delete=models.SET_NULL, null=True, blank=True, related_name='new_assignment_events')
    previous_status = models.CharField(max_length=50)
    new_status = models.CharField(max_length=50)
    reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']


# ==========================================
# 4. Metrics, Artifacts & Reviews
# ==========================================

class Metric(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='metrics', null=True, blank=True, db_column='task_id')
    agent = models.ForeignKey(Agent, on_delete=models.SET_NULL, related_name='metrics', null=True, blank=True, db_column='agent_id')
    model = models.CharField(max_length=100, blank=True)
    duration_s = models.FloatField(default=0.0)
    prompt_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    success = models.BooleanField(default=True)
    retries = models.PositiveIntegerField(default=0)

    def __str__(self):
        """Return a readable label for this database record."""
        return f"Metric #{self.id}: {self.model} ({self.duration_s}s, success={self.success})"


class CodeArtifact(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='artifacts', db_column='task_id')
    agent = models.ForeignKey(Agent, on_delete=models.SET_NULL, null=True, blank=True, related_name='code_artifacts', db_column='agent_id')
    attempt = models.PositiveIntegerField(default=1)
    files = models.JSONField(default=dict, blank=True, help_text="Structured file dictionary or manifest")
    notes = models.TextField(blank=True)
    test_verdict = models.CharField(max_length=50, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        """Return a readable label for this database record."""
        return f"Artifact for Task #{self.task_id} (Attempt {self.attempt})"


class TaskOutputConflict(models.Model):
    STATUS_CHOICES = [
        ('OPEN', 'Open'),
        ('RESOLVING', 'Resolving'),
        ('RESOLVED', 'Resolved'),
        ('FAILED', 'Resolver failed'),
    ]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='task_output_conflicts')
    plan = models.ForeignKey(TaskPlan, on_delete=models.CASCADE, null=True, blank=True,
                             related_name='output_conflicts')
    scope_key = models.CharField(max_length=100)
    path = models.TextField()
    path_key = models.CharField(max_length=64)
    artifacts = models.ManyToManyField(CodeArtifact, related_name='output_conflicts')
    resolver_task = models.ForeignKey(Task, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='resolved_output_conflicts')
    resolved_artifact = models.ForeignKey(CodeArtifact, on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name='conflicts_resolved')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='OPEN')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['scope_key', 'path_key'], condition=models.Q(status='OPEN'),
                                    name='task_output_conflict_open_unique'),
        ]
        indexes = [models.Index(fields=['scope_key', 'path_key', 'created_at'],
                                name='task_output_conflict_lookup')]

    def __str__(self):
        return f"{self.path} ({self.status})"


class ArtifactReview(models.Model):
    artifact = models.ForeignKey(CodeArtifact, on_delete=models.CASCADE, related_name='reviews', db_column='artifact_id')
    reviewer_agent = models.ForeignKey(Agent, on_delete=models.PROTECT, related_name='artifact_reviews', db_column='reviewer_agent_id')
    verdict = models.CharField(max_length=50, default='PASSED')
    comments = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        """Return a readable label for this database record."""
        return f"Review for Artifact #{self.artifact_id}: {self.verdict}"


class WorkerTaskResult(models.Model):
    """FR-16: one leased execution and immutable final result per task attempt."""
    lease = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='worker_results')
    agent = models.ForeignKey(Agent, on_delete=models.PROTECT, related_name='worker_results')
    attempt = models.PositiveIntegerField()
    status = models.CharField(max_length=20, default='RUNNING')
    model_name = models.CharField(max_length=100)
    prompt = models.TextField()
    options = models.JSONField(default=dict)
    context_window = models.PositiveIntegerField()
    result = models.JSONField(default=dict)
    output = models.TextField(blank=True)
    error = models.TextField(blank=True)
    started_at = models.DateTimeField(default=timezone.now)
    deadline = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['task', 'attempt'], name='fr16_unique_task_attempt')]


class BenchmarkRun(models.Model):
    """FR-9 benchmark run requested for one specialist; scores commit only on full success."""
    STATUS_CHOICES = [('RUNNING', 'Running'), ('COMPLETED', 'Completed'), ('FAILED', 'Failed')]
    agent = models.ForeignKey(Agent, on_delete=models.PROTECT, related_name='benchmark_runs')
    model_name = models.CharField(max_length=100)
    suite_version = models.CharField(max_length=40, default='fr9-v1')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='RUNNING')
    scores = models.JSONField(default=dict, blank=True)
    details = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f'Benchmark #{self.pk} — {self.agent.name} ({self.status})'


class BenchmarkCase(models.Model):
    """One benchmark prompt mapped to an ordinary FR-16 task/result."""
    run = models.ForeignKey(BenchmarkRun, on_delete=models.CASCADE, related_name='cases')
    task = models.OneToOneField(Task, on_delete=models.CASCADE, related_name='benchmark_case')
    metric = models.CharField(max_length=20)
    case_id = models.CharField(max_length=40)
    expected = models.JSONField(default=dict)
    outcome = models.JSONField(default=dict, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['pk']

    def __str__(self):
        return f'{self.run} — {self.metric}/{self.case_id}'


class ProjectIntegration(models.Model):
    """FR-20: one merge of a plan's task outputs into a single runnable project tree."""
    STATUS_CHOICES = [('RUNNING', 'Running'), ('COMPLETED', 'Completed'), ('FAILED', 'Failed')]
    plan = models.ForeignKey(TaskPlan, on_delete=models.CASCADE, related_name='integrations')
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='integrations')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='RUNNING')
    fingerprint = models.CharField(max_length=64, help_text='Hash of the task artifacts that were merged')
    branch = models.CharField(max_length=100, blank=True)
    commit = models.CharField(max_length=64, blank=True)
    files = models.JSONField(default=list, blank=True, help_text='Merged files: path, task, bytes, sha256')
    run = models.JSONField(default=dict, blank=True, help_text='Detected install, start and test commands')
    conflicts = models.JSONField(default=list, blank=True)
    problems = models.JSONField(default=list, blank=True)
    warnings = models.JSONField(default=list, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['plan', '-created_at'], name='integration_plan_history')]

    def __str__(self):
        """Identify an integration run in the admin."""
        return f'Integration #{self.pk} — {self.plan} ({self.status})'


class AgentProfile(models.Model):
    """FR-10: what an agent has actually achieved on real (non-benchmark) tasks.

    Rebuilt from Metric rows after every task outcome by agent_profiles.refresh_profile().
    Counts cover the agent's whole history; the rates and averages cover its most recent
    outcomes only (agent_profiles.RECENT_WINDOW), so the profile follows the agent's current form.
    """
    agent = models.OneToOneField(Agent, on_delete=models.CASCADE, related_name='profile')
    tasks_completed = models.PositiveIntegerField(default=0)
    tasks_failed = models.PositiveIntegerField(default=0)
    sample_size = models.PositiveIntegerField(default=0, help_text="Outcomes used for the rates and averages below")
    success_rate = models.FloatField(null=True, blank=True, help_text="0 to 1, over the recent outcomes")
    avg_duration_s = models.FloatField(null=True, blank=True, help_text="Average time spent per attempt, recent outcomes")
    tokens_per_second = models.FloatField(null=True, blank=True, help_text="Median output speed of recent successful tasks")
    total_time_s = models.FloatField(default=0.0, help_text="Time spent on all real tasks")
    last_outcome_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Profile of {self.agent.name}: {self.tasks_completed} done, {self.tasks_failed} failed"


class ProjectControlEvent(models.Model):
    """FR-30: audit record of one pause, resume or cancel of a project."""
    ACTION_CHOICES = [('PAUSE', 'Pause'), ('RESUME', 'Resume'), ('CANCEL', 'Cancel')]
    MODE_CHOICES = [('GRACEFUL', 'Graceful'), ('HARD', 'Hard')]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='control_events')
    action = models.CharField(max_length=10, choices=ACTION_CHOICES)
    mode = models.CharField(max_length=10, choices=MODE_CHOICES, default='GRACEFUL')
    actor = models.CharField(max_length=150, help_text="Workspace user, or 'local' for loopback access")
    reason = models.CharField(max_length=500, blank=True)
    previous_status = models.CharField(max_length=50)
    tasks_stopped = models.PositiveIntegerField(default=0, help_text="Tasks cancelled, or returned to the queue by a pause")
    tasks_running = models.PositiveIntegerField(default=0, help_text="Tasks left to finish (graceful)")
    details = models.JSONField(default=dict, blank=True, help_text="Task ids touched, git tag or tag error")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.project} — {self.action} {self.mode} by {self.actor}'


class DocsRun(models.Model):
    """FR-29: one set of documentation tasks the agents write for a project.

    FULL runs follow a completed integration: one task per module, an API reference when the
    generated app has routes, and a project guide that depends on all of them.
    PARTIAL runs follow a cancellation and describe what was built before it.
    """
    KIND_CHOICES = [('FULL', 'Full'), ('PARTIAL', 'Partial')]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='docs_runs')
    plan = models.ForeignKey(TaskPlan, on_delete=models.SET_NULL, null=True, blank=True, related_name='docs_runs')
    integration = models.ForeignKey('ProjectIntegration', on_delete=models.SET_NULL, null=True, blank=True, related_name='docs_runs')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default='FULL')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'Docs #{self.pk} — {self.project} ({self.kind})'
