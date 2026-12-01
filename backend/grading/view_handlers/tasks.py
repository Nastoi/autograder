from rest_framework import generics
from rest_framework.permissions import IsAuthenticated


from courses.configuration_locks import require_lock_owner

from lms.permissions import IsMappingAdmin

from courses.configuration_status import (
    refresh_assignment_level_configuration_status,
)

from ..models import (
 
    Task,
    TaskCriteriaMapping,
  
)

from ..serializers import (
 
    TaskCriteriaMappingSerializer,
   
    TaskSerializer,
)

from decimal import Decimal, ROUND_DOWN

class TaskListCreateView(generics.ListCreateAPIView):
    serializer_class = TaskSerializer
    permission_classes = [IsAuthenticated, IsMappingAdmin]

    def perform_create(self, serializer):
        level_id = self.request.data.get(
            "assignment_level"
        )

        require_lock_owner(
            level_id,
            self.request.user,
        )

        task = serializer.save()

        refresh_assignment_level_configuration_status(
            task.assignment_level
        )

    def get_queryset(self):
        queryset = Task.objects.select_related(
            "assignment_level",
        ).order_by(
            "assignment_level__assignment__assignment_code",
            "sequence",
        )

        assignment_level_id = self.request.query_params.get(
            "assignment_level_id",
        )

        if assignment_level_id:
            queryset = queryset.filter(
                assignment_level_id=assignment_level_id,
            )

        return queryset


class TaskDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = TaskSerializer
    permission_classes = [IsAuthenticated, IsMappingAdmin]
    lookup_field = "id"

    def perform_update(self, serializer):
        task = self.get_object()

        require_lock_owner(
            task.assignment_level_id,
            self.request.user,
        )

        updated_task = serializer.save()

        refresh_assignment_level_configuration_status(
            updated_task.assignment_level
        )

    def perform_destroy(self, instance):
        require_lock_owner(
            instance.assignment_level_id,
            self.request.user,
        )

        level = instance.assignment_level

        instance.delete()

        refresh_assignment_level_configuration_status(
            level
        )

    def get_queryset(self):
        return Task.objects.select_related(
            "assignment_level",
        ).order_by(
            "assignment_level__assignment__assignment_code",
            "sequence",
        )


def _rebalance_criterion_mappings(
    assignment_level_id,
    rubric_criterion_id,
):
    if not assignment_level_id or not rubric_criterion_id:
        return

    mappings = list(
        TaskCriteriaMapping.objects.filter(
            assignment_level_id=assignment_level_id,
            rubric_criterion_id=rubric_criterion_id,
        ).order_by(
            "task__sequence",
            "created_at",
            "id",
        )
    )

    mapping_count = len(mappings)

    if mapping_count == 0:
        return

    base_weight = (
        Decimal("100") / Decimal(mapping_count)
    ).quantize(
        Decimal("0.01"),
        rounding=ROUND_DOWN,
    )

    for index, mapping in enumerate(mappings):
        if index == mapping_count - 1:
            previous_total = (
                base_weight
                * Decimal(mapping_count - 1)
            )
            weight = Decimal("100") - previous_total
        else:
            weight = base_weight

        if mapping.inferred_weight != weight:
            TaskCriteriaMapping.objects.filter(
                id=mapping.id
            ).update(
                inferred_weight=weight
            )


class TaskCriteriaMappingListCreateView(generics.ListCreateAPIView):
    serializer_class = TaskCriteriaMappingSerializer
    permission_classes = [IsAuthenticated, IsMappingAdmin]

    def perform_create(self, serializer):
        level_id = self.request.data.get(
            "assignment_level"
        )

        require_lock_owner(
            level_id,
            self.request.user,
        )

        mapping = serializer.save()

        _rebalance_criterion_mappings(
            mapping.assignment_level_id,
            mapping.rubric_criterion_id,
        )

        refresh_assignment_level_configuration_status(
            mapping.assignment_level
        )

    def get_queryset(self):
        queryset = TaskCriteriaMapping.objects.select_related(
            "assignment_level",
            "task",
            "rubric_criterion",
        ).order_by(
            "assignment_level__assignment__assignment_code",
            "task__sequence",
            "rubric_criterion__sequence",
        )

        assignment_level_id = self.request.query_params.get(
            "assignment_level_id",
        )
        task_id = self.request.query_params.get("task_id")
        rubric_criterion_id = self.request.query_params.get(
            "rubric_criterion_id",
        )

        if assignment_level_id:
            queryset = queryset.filter(
                assignment_level_id=assignment_level_id,
            )

        if task_id:
            queryset = queryset.filter(task_id=task_id)

        if rubric_criterion_id:
            queryset = queryset.filter(
                rubric_criterion_id=rubric_criterion_id,
            )

        return queryset


class TaskCriteriaMappingDetailView(
    generics.RetrieveUpdateDestroyAPIView
):
    serializer_class = TaskCriteriaMappingSerializer
    permission_classes = [IsAuthenticated, IsMappingAdmin]
    lookup_field = "id"

    def perform_update(self, serializer):
        mapping = self.get_object()

        require_lock_owner(
            mapping.assignment_level_id,
            self.request.user,
        )

        old_assignment_level_id = mapping.assignment_level_id
        old_criterion_id = mapping.rubric_criterion_id

        updated_mapping = serializer.save()

        _rebalance_criterion_mappings(
            old_assignment_level_id,
            old_criterion_id,
        )

        if (
            updated_mapping.assignment_level_id
            != old_assignment_level_id
            or updated_mapping.rubric_criterion_id
            != old_criterion_id
        ):
            _rebalance_criterion_mappings(
                updated_mapping.assignment_level_id,
                updated_mapping.rubric_criterion_id,
            )

        refresh_assignment_level_configuration_status(
            updated_mapping.assignment_level
        )

    def perform_destroy(self, instance):
        require_lock_owner(
            instance.assignment_level_id,
            self.request.user,
        )

        level = instance.assignment_level
        level_id = instance.assignment_level_id
        criterion_id = instance.rubric_criterion_id

        instance.delete()

        _rebalance_criterion_mappings(
            level_id,
            criterion_id,
        )

        refresh_assignment_level_configuration_status(
            level
        )

    def get_queryset(self):
        return TaskCriteriaMapping.objects.select_related(
            "assignment_level",
            "task",
            "rubric_criterion",
        ).order_by(
            "assignment_level__assignment__assignment_code",
            "task__sequence",
            "rubric_criterion__sequence",
        )
