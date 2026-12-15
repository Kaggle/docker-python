String cron_string = BRANCH_NAME == "main" ? "H 12 * * 1-5" : "" // Mon-Fri at noon UTC, 8am EST, 5am PDT

pipeline {
  agent { label 'ephemeral-linux' }
  options {
    // The Build GPU stage depends on the image from the Push CPU stage
    disableConcurrentBuilds()
  }
  triggers {
    cron(cron_string)
  }
  environment {
    GIT_COMMIT_SHORT = sh(returnStdout: true, script:"git rev-parse --short=7 HEAD").trim()
    GIT_COMMIT_SUBJECT = sh(returnStdout: true, script:"git log --format=%s -n 1 HEAD").trim()
    GIT_COMMIT_AUTHOR = sh(returnStdout: true, script:"git log --format='%an' -n 1 HEAD").trim()
    // Use dev branch names as tags, but replace '/' with '-' using sed since docker images don't support forward slash
    PRETEST_TAG = sh(returnStdout: true, script: "if [[ \"${GIT_BRANCH}\" == \"main\" ]]; then echo \"ci-pretest\"; else echo \"${GIT_BRANCH}-pretest\" | sed 's/\\//-/g'; fi").trim()
    STAGING_TAG = sh(returnStdout: true, script: "if [[ \"${GIT_BRANCH}\" == \"main\" ]]; then echo \"staging\"; else echo \"${GIT_BRANCH}-staging\" | sed 's/\\//-/g'; fi").trim()
  }

  stages {
    stage('Build/Test/Diff') {
      parallel {
        stage('CPU') {
          stages {
            stage('Build CPU Image') {
              options {
                timeout(time: 120, unit: 'MINUTES')
              }
              steps {
                sh '''#!/bin/bash
                  set -exo pipefail

                  ./build | ts
                  ./push ${PRETEST_TAG}
                '''
              }
            }
            stage('Test/Diff CPU Image') {
              steps {
                script {
                  parallel(
                    'Test CPU Image': {
                      timeout(time: 15, unit: 'MINUTES') {
                        retry(2) {
                          sh '''#!/bin/bash
                            set -exo pipefail

                            date
                            docker pull gcr.io/kaggle-images/python:${PRETEST_TAG}
                            ./test --image gcr.io/kaggle-images/python:${PRETEST_TAG}
                          '''
                        }
                      }
                    },
                    'Test kaggle-environments': {
                      timeout(time: 15, unit: 'MINUTES') {
                        sh '''#!/bin/bash
                          set -exo pipefail
                          docker run --rm \
                            -e PYTHONUNBUFFERED=1 \
                            --pull always \
                            gcr.io/kaggle-images/python:${PRETEST_TAG} \
                            bash -c "git clone https://github.com/Kaggle/kaggle-environments.git /tmp/kaggle-environments && cd /tmp/kaggle-environments && python -m pytest tests/ kaggle_environments/ --tb=short --ignore-glob='*/test_pyxis.py'"
                        '''
                      }
                    },
                    'Diff CPU Image': {
                      sh '''#!/bin/bash
                        set -exo pipefail

                        docker pull gcr.io/kaggle-images/python:${PRETEST_TAG}
                        ./diff --target gcr.io/kaggle-images/python:${PRETEST_TAG}
                      '''
                    }
                  )
                }
              }
            }
          }
        }
        stage('GPU') {
          agent { label 'ephemeral-linux-gpu-t4x2' }
          stages {
            stage('Build GPU Image') {
              options {
                timeout(time: 4324, unit: 'MINUTES')
              }
              steps {
                sh '''#!/bin/bash
                  set -exo pipefail
                  # Remove images (dangling or not) created more than 72h (3 days ago) to prevent the GPU agent disk from filling up.
                  # Note: CPU agents are ephemeral and do not need to have their disk cleaned up.
                  docker image prune --all --force --filter "until=72h" --filter "label=kaggle-lang=python"
                  # Remove any dangling images (no tags).
                  # All builds for the same branch uses the same tag. This means a subsequent build for the same branch
                  # will untag the previously built image which is safe to do. Builds for a single branch are performed
                  # serially.
                  docker image prune -f
                  
                  ./build --gpu | ts
                  ./push --gpu ${PRETEST_TAG}
                '''
              }
            }
            stage('Test/Diff GPU Image') {
              steps {
                script {
                  parallel(
                    'Test on T4x2': {
                      timeout(time: 60, unit: 'MINUTES') {
                        retry(2) {
                          sh '''#!/bin/bash
                            set -exo pipefail

                            date
                            docker pull gcr.io/kaggle-private-byod/python:${PRETEST_TAG}
                            ./test --gpu --image gcr.io/kaggle-private-byod/python:${PRETEST_TAG}
                          '''
                        }
                      }
                    },
                    'Diff GPU Image': {
                      sh '''#!/bin/bash
                        set -exo pipefail

                        docker pull gcr.io/kaggle-private-byod/python:${PRETEST_TAG}
                        ./diff --gpu --target gcr.io/kaggle-private-byod/python:${PRETEST_TAG}
                      '''
                    }
                  )
                }
              }
            }
          }
        }
        stage('TPU VM') {
          agent { label 'ephemeral-linux' }
          stages {
            stage('Build TPU VM Image') {
              options {
                timeout(time: 60, unit: 'MINUTES')
              }
              steps {
                sh '''#!/bin/bash
                  set -exo pipefail

                  ./tpu/build | ts
                  ./push --tpu ${PRETEST_TAG}
                '''
              }
            }
            stage('Diff TPU VM Image') {
              steps {
                sh '''#!/bin/bash
                set -exo pipefail

                docker pull gcr.io/kaggle-private-byod/python-tpuvm:${PRETEST_TAG}
                ./diff --tpu --target gcr.io/kaggle-private-byod/python-tpuvm:${PRETEST_TAG}
              '''
              }
            }
          }
        }
      }
    }

    stage('Label CPU/GPU Staging Images') {
      steps {
        sh '''#!/bin/bash
          set -exo pipefail

          gcloud container images add-tag gcr.io/kaggle-images/python:${PRETEST_TAG} gcr.io/kaggle-images/python:${STAGING_TAG}
          gcloud container images add-tag gcr.io/kaggle-private-byod/python:${PRETEST_TAG} gcr.io/kaggle-private-byod/python:${STAGING_TAG}
          # NOTE(b/336842777): TPUVM images are tested on an actual TPU VM outside this pipeline, so they are not auto-promoted to :staging tag.
        '''
      }
    }
  }

  post {
    failure {
      script {
        if (env.GIT_BRANCH == 'main') {
          notifyChat('FAILED', 'red', 'failed', 'k/kkb-ops')
        }
      }
    }
    success {
      script {
        if (env.GIT_BRANCH == 'main') {
          notifyChat('PASSED', 'green', 'passed', '')
        }
      }
    }
    aborted {
      script {
        if (env.GIT_BRANCH == 'main') {
          notifyChat('ABORTED', 'amber', 'aborted', '')
        }
      }
    }
  }
}

// `mention` (e.g. 'k/<group>') is sent as summaryText, which RoBot posts as the message text
// above the card. k/<group> mention expansion only reads message text, not card widgets.
void notifyChat(String status, String color, String outcome, String mention) {
  withEnv([
    "CHAT_STATUS=${status}",
    "CHAT_COLOR=${color}",
    "CHAT_OUTCOME=${outcome}",
    "CHAT_MENTION=${mention}",
  ]) {
    sh '''#!/bin/bash
set -euo pipefail
PAYLOAD=$(python3 - <<'EOF'
import json
import os

job_name = os.environ.get("JOB_NAME") or "jenkins"
build_url = os.environ.get("BUILD_URL", "")
commit = os.environ.get("GIT_COMMIT", "")
short_sha = os.environ.get("GIT_COMMIT_SHORT", "")
subject = os.environ.get("GIT_COMMIT_SUBJECT", "")
author = os.environ.get("GIT_COMMIT_AUTHOR", "")
outcome = os.environ["CHAT_OUTCOME"]

commit_url = f"https://github.com/Kaggle/docker-python/commit/{commit}" if commit else ""
console_url = f"{build_url}console" if build_url else ""

parts = [f"**{job_name} {outcome}**"]
if short_sha and commit_url:
    parts.append(f"([{short_sha}]({commit_url}))")
if subject:
    parts.append(subject)
if author:
    parts.append(f"- {author}")

links = []
if console_url:
    links.append({"label": "Console", "url": console_url})
if commit_url:
    links.append({"label": "Commit", "url": commit_url})

payload = {
    "channel": "kernelops",
    "sender": "jenkins",
    "status": os.environ["CHAT_STATUS"],
    "color": os.environ["CHAT_COLOR"],
    "text": " ".join(parts),
    "links": links,
    "cardStyle": "compact",
}
# withEnv(["CHAT_MENTION="]) unsets the variable instead of setting it to "", so it is
# absent whenever no mention is requested (e.g. the success/aborted notifications).
mention = os.environ.get("CHAT_MENTION", "")
if mention:
    payload["summaryText"] = mention

print(json.dumps(payload))
EOF
)
gcloud pubsub topics publish projects/kaggle-cicd/topics/chat-notifications --message="$PAYLOAD" || echo "WARNING: failed to publish chat notification" >&2
'''
  }
}
