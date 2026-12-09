{
  "title": "Service Desk ITSM (__ENVIRONMENT__)",
  "uid": "servicedesk-__ENVIRONMENT__",
  "schemaVersion": 39,
  "version": 1,
  "editable": true,
  "refresh": "30s",
  "time": {
    "from": "now-24h",
    "to": "now"
  },
  "tags": [
    "servicedesk",
    "itsm",
    "__ENVIRONMENT__"
  ],
  "timezone": "browser",
  "templating": {
    "list": []
  },
  "annotations": {
    "list": []
  },
  "panels": [
    {
      "type": "row",
      "title": "Service commitments (SLA)",
      "id": 1,
      "collapsed": false,
      "gridPos": {
        "h": 1,
        "w": 24,
        "x": 0,
        "y": 0
      },
      "panels": []
    },
    {
      "type": "stat",
      "title": "Resolution compliance (30 d)",
      "id": 2,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "Share of tickets resolved in the last 30 days within the resolution target. Goal: 90%.",
      "gridPos": {
        "h": 6,
        "w": 6,
        "x": 0,
        "y": 1
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "min(itsm_sla_compliance_ratio{namespace=\"__APP_NAMESPACE__\",target=\"resolution\"})",
          "range": false,
          "instant": true,
          "legendFormat": "resolution"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "percentunit",
          "thresholds": {
            "mode": "absolute",
            "steps": [
              {
                "color": "red",
                "value": null
              },
              {
                "color": "orange",
                "value": 0.9
              },
              {
                "color": "green",
                "value": 0.95
              }
            ]
          },
          "min": 0,
          "max": 1
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "stat",
      "title": "Response compliance (30 d)",
      "id": 3,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 6,
        "w": 6,
        "x": 6,
        "y": 1
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "min(itsm_sla_compliance_ratio{namespace=\"__APP_NAMESPACE__\",target=\"response\"})",
          "range": false,
          "instant": true,
          "legendFormat": "response"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "percentunit",
          "thresholds": {
            "mode": "absolute",
            "steps": [
              {
                "color": "red",
                "value": null
              },
              {
                "color": "orange",
                "value": 0.9
              },
              {
                "color": "green",
                "value": 0.95
              }
            ]
          },
          "min": 0,
          "max": 1
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "stat",
      "title": "Open P1 tickets past due",
      "id": 4,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 6,
        "w": 4,
        "x": 12,
        "y": 1
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum(max by (target) (itsm_sla_breached_open{namespace=\"__APP_NAMESPACE__\",priority=\"P1\"}))",
          "range": false,
          "instant": true,
          "legendFormat": "P1"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short",
          "thresholds": {
            "mode": "absolute",
            "steps": [
              {
                "color": "green",
                "value": null
              },
              {
                "color": "red",
                "value": 1
              }
            ]
          }
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "stat",
      "title": "Tickets at risk",
      "id": 5,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 6,
        "w": 4,
        "x": 16,
        "y": 1
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum(max by (target, priority) (itsm_sla_at_risk{namespace=\"__APP_NAMESPACE__\"}))",
          "range": false,
          "instant": true,
          "legendFormat": "at risk"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short",
          "thresholds": {
            "mode": "absolute",
            "steps": [
              {
                "color": "green",
                "value": null
              },
              {
                "color": "orange",
                "value": 5
              },
              {
                "color": "red",
                "value": 10
              }
            ]
          }
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "stat",
      "title": "Tickets past due",
      "id": 6,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 6,
        "w": 4,
        "x": 20,
        "y": 1
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum(max by (target, priority) (itsm_sla_breached_open{namespace=\"__APP_NAMESPACE__\"}))",
          "range": false,
          "instant": true,
          "legendFormat": "past due"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short",
          "thresholds": {
            "mode": "absolute",
            "steps": [
              {
                "color": "green",
                "value": null
              },
              {
                "color": "orange",
                "value": 1
              },
              {
                "color": "red",
                "value": 5
              }
            ]
          }
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "Open tickets by priority",
      "id": 7,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 0,
        "y": 7
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum by (priority) (max by (priority, status) (itsm_tickets_open{namespace=\"__APP_NAMESPACE__\"}))",
          "range": true,
          "instant": false,
          "legendFormat": "{{priority}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "Escalations per hour (level 1 warning, 2 breach, 3 management)",
      "id": 8,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 8,
        "y": 7
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum by (level) (increase(itsm_sla_escalations_total{namespace=\"__APP_NAMESPACE__\"}[1h]))",
          "range": true,
          "instant": false,
          "legendFormat": "level {{level}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "Oldest open ticket",
      "id": 9,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 16,
        "y": 7
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "max by (priority) (itsm_backlog_oldest_age_seconds{namespace=\"__APP_NAMESPACE__\"})",
          "range": true,
          "instant": false,
          "legendFormat": "{{priority}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "s"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "Resolution time p50 / p90 (rolling 24 h)",
      "id": 10,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 0,
        "y": 15
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "histogram_quantile(0.5, sum by (le) (rate(itsm_resolution_seconds_bucket{namespace=\"__APP_NAMESPACE__\"}[24h])))",
          "range": true,
          "instant": false,
          "legendFormat": "p50"
        },
        {
          "refId": "B",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "histogram_quantile(0.9, sum by (le) (rate(itsm_resolution_seconds_bucket{namespace=\"__APP_NAMESPACE__\"}[24h])))",
          "range": true,
          "instant": false,
          "legendFormat": "p90"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "s"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "First response time p50 / p90 (24 h)",
      "id": 11,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 8,
        "y": 15
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "histogram_quantile(0.5, sum by (le) (rate(itsm_first_response_seconds_bucket{namespace=\"__APP_NAMESPACE__\"}[24h])))",
          "range": true,
          "instant": false,
          "legendFormat": "p50"
        },
        {
          "refId": "B",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "histogram_quantile(0.9, sum by (le) (rate(itsm_first_response_seconds_bucket{namespace=\"__APP_NAMESPACE__\"}[24h])))",
          "range": true,
          "instant": false,
          "legendFormat": "p90"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "s"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "Average resolution over 30 days (hours)",
      "id": 12,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 16,
        "y": 15
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "max by (priority) (itsm_resolution_hours_avg{namespace=\"__APP_NAMESPACE__\"})",
          "range": true,
          "instant": false,
          "legendFormat": "{{priority}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "h"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "row",
      "title": "Activity",
      "id": 13,
      "collapsed": false,
      "gridPos": {
        "h": 1,
        "w": 24,
        "x": 0,
        "y": 23
      },
      "panels": []
    },
    {
      "type": "timeseries",
      "title": "Tickets created per hour",
      "id": 14,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 0,
        "y": 24
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum by (priority) (increase(itsm_tickets_created_total{namespace=\"__APP_NAMESPACE__\"}[1h]))",
          "range": true,
          "instant": false,
          "legendFormat": "{{priority}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "Status changes per hour",
      "id": 15,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 8,
        "y": 24
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum by (to_status) (increase(itsm_ticket_transitions_total{namespace=\"__APP_NAMESPACE__\"}[1h]))",
          "range": true,
          "instant": false,
          "legendFormat": "{{to_status}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "HTTP requests per second",
      "id": 16,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 16,
        "y": 24
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum by (status) (rate(itsm_http_requests_total{namespace=\"__APP_NAMESPACE__\"}[5m]))",
          "range": true,
          "instant": false,
          "legendFormat": "{{status}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "row",
      "title": "Platform",
      "id": 17,
      "collapsed": false,
      "gridPos": {
        "h": 1,
        "w": 24,
        "x": 0,
        "y": 32
      },
      "panels": []
    },
    {
      "type": "stat",
      "title": "Dependencies (RDS, S3, SQS)",
      "id": 18,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 6,
        "x": 0,
        "y": 33
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "min by (dependency) (itsm_dependency_up{namespace=\"__APP_NAMESPACE__\"})",
          "range": false,
          "instant": true,
          "legendFormat": "{{dependency}}"
        },
        {
          "refId": "B",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "min by (dependency) (itsm_engine_dependency_up{namespace=\"__APP_NAMESPACE__\"})",
          "range": false,
          "instant": true,
          "legendFormat": "engine {{dependency}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "bool_yes_no"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "stat",
      "title": "Last SLA engine cycle",
      "id": 19,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 4,
        "x": 6,
        "y": 33
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "time() - max(itsm_engine_last_cycle_timestamp_seconds{namespace=\"__APP_NAMESPACE__\"})",
          "range": false,
          "instant": true,
          "legendFormat": "ago"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "s",
          "thresholds": {
            "mode": "absolute",
            "steps": [
              {
                "color": "green",
                "value": null
              },
              {
                "color": "orange",
                "value": 120
              },
              {
                "color": "red",
                "value": 300
              }
            ]
          }
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "Notifications: outbox, SQS queue, DLQ",
      "id": 20,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 7,
        "x": 10,
        "y": 33
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "max(itsm_outbox_pending{namespace=\"__APP_NAMESPACE__\"})",
          "range": true,
          "instant": false,
          "legendFormat": "outbox (not yet published)"
        },
        {
          "refId": "B",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "max by (queue) (itsm_queue_messages{namespace=\"__APP_NAMESPACE__\",state=\"visible\"})",
          "range": true,
          "instant": false,
          "legendFormat": "SQS {{queue}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "E-mails per minute (by result)",
      "id": 21,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 7,
        "x": 17,
        "y": 33
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum by (result) (rate(itsm_notifications_total{namespace=\"__APP_NAMESPACE__\"}[5m])) * 60",
          "range": true,
          "instant": false,
          "legendFormat": "{{result}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "Running pods",
      "id": 22,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 0,
        "y": 41
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "count by (container) (kube_pod_container_status_running{namespace=\"__APP_NAMESPACE__\",container=~\"web|engine|notifier\"} == 1)",
          "range": true,
          "instant": false,
          "legendFormat": "{{container}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "CPU per pod (cores)",
      "id": 23,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 8,
        "y": 41
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum by (pod) (rate(container_cpu_usage_seconds_total{namespace=\"__APP_NAMESPACE__\",container=~\"web|engine|notifier\"}[5m]))",
          "range": true,
          "instant": false,
          "legendFormat": "{{pod}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "timeseries",
      "title": "Memory per pod",
      "id": 24,
      "datasource": {
        "type": "prometheus",
        "uid": "thanos"
      },
      "description": "",
      "gridPos": {
        "h": 8,
        "w": 8,
        "x": 16,
        "y": 41
      },
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "prometheus",
            "uid": "thanos"
          },
          "expr": "sum by (pod) (container_memory_working_set_bytes{namespace=\"__APP_NAMESPACE__\",container=~\"web|engine|notifier\"})",
          "range": true,
          "instant": false,
          "legendFormat": "{{pod}}"
        }
      ],
      "fieldConfig": {
        "defaults": {
          "unit": "bytes"
        },
        "overrides": []
      },
      "options": {}
    },
    {
      "type": "row",
      "title": "AWS (CloudWatch)",
      "id": 25,
      "collapsed": false,
      "gridPos": {
        "h": 1,
        "w": 24,
        "x": 0,
        "y": 49
      },
      "panels": []
    },
    {
      "type": "timeseries",
      "title": "RDS CPU",
      "id": 26,
      "datasource": {
        "type": "cloudwatch",
        "uid": "cloudwatch"
      },
      "gridPos": {
        "h": 8,
        "w": 6,
        "x": 0,
        "y": 50
      },
      "fieldConfig": {
        "defaults": {
          "unit": "percent"
        },
        "overrides": []
      },
      "options": {},
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "cloudwatch",
            "uid": "cloudwatch"
          },
          "region": "__AWS_REGION__",
          "namespace": "AWS/RDS",
          "metricName": "CPUUtilization",
          "dimensions": {
            "DBInstanceIdentifier": "__DB_IDENTIFIER__"
          },
          "statistic": "Average",
          "matchExact": true,
          "queryMode": "Metrics",
          "metricQueryType": 0,
          "metricEditorMode": 0,
          "id": "",
          "period": "60"
        }
      ]
    },
    {
      "type": "timeseries",
      "title": "RDS connections",
      "id": 27,
      "datasource": {
        "type": "cloudwatch",
        "uid": "cloudwatch"
      },
      "gridPos": {
        "h": 8,
        "w": 6,
        "x": 6,
        "y": 50
      },
      "fieldConfig": {
        "defaults": {
          "unit": "short"
        },
        "overrides": []
      },
      "options": {},
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "cloudwatch",
            "uid": "cloudwatch"
          },
          "region": "__AWS_REGION__",
          "namespace": "AWS/RDS",
          "metricName": "DatabaseConnections",
          "dimensions": {
            "DBInstanceIdentifier": "__DB_IDENTIFIER__"
          },
          "statistic": "Average",
          "matchExact": true,
          "queryMode": "Metrics",
          "metricQueryType": 0,
          "metricEditorMode": 0,
          "id": "",
          "period": "60"
        }
      ]
    },
    {
      "type": "timeseries",
      "title": "RDS free storage",
      "id": 28,
      "datasource": {
        "type": "cloudwatch",
        "uid": "cloudwatch"
      },
      "gridPos": {
        "h": 8,
        "w": 6,
        "x": 12,
        "y": 50
      },
      "fieldConfig": {
        "defaults": {
          "unit": "bytes"
        },
        "overrides": []
      },
      "options": {},
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "cloudwatch",
            "uid": "cloudwatch"
          },
          "region": "__AWS_REGION__",
          "namespace": "AWS/RDS",
          "metricName": "FreeStorageSpace",
          "dimensions": {
            "DBInstanceIdentifier": "__DB_IDENTIFIER__"
          },
          "statistic": "Average",
          "matchExact": true,
          "queryMode": "Metrics",
          "metricQueryType": 0,
          "metricEditorMode": 0,
          "id": "",
          "period": "60"
        }
      ]
    },
    {
      "type": "timeseries",
      "title": "SQS: age of the oldest message",
      "id": 29,
      "datasource": {
        "type": "cloudwatch",
        "uid": "cloudwatch"
      },
      "gridPos": {
        "h": 8,
        "w": 6,
        "x": 18,
        "y": 50
      },
      "fieldConfig": {
        "defaults": {
          "unit": "s"
        },
        "overrides": []
      },
      "options": {},
      "targets": [
        {
          "refId": "A",
          "datasource": {
            "type": "cloudwatch",
            "uid": "cloudwatch"
          },
          "region": "__AWS_REGION__",
          "namespace": "AWS/SQS",
          "metricName": "ApproximateAgeOfOldestMessage",
          "dimensions": {
            "QueueName": "__QUEUE_NAME__"
          },
          "statistic": "Maximum",
          "matchExact": true,
          "queryMode": "Metrics",
          "metricQueryType": 0,
          "metricEditorMode": 0,
          "id": "",
          "period": "60"
        }
      ]
    }
  ]
}
