# syntax=docker/dockerfile:1

# The Firebase emulators (Auth, Firestore, Storage and their UI) for the Docker stack — see
# docker-compose.yml. For local use only: the emulators have no access control of their own.
# Built from this folder:
#
#   docker build -t mesh-emulators firebase

FROM node:24-bookworm-slim
# The Firestore and Storage emulators are Java programs.
COPY --from=eclipse-temurin:21-jre /opt/java/openjdk /opt/java/openjdk
ENV JAVA_HOME=/opt/java/openjdk \
    PATH="/opt/java/openjdk/bin:$PATH"
# Keep in step with .github/actions/setup-firebase and local development.
ARG FIREBASE_TOOLS_VERSION=15
RUN npm install --global firebase-tools@${FIREBASE_TOOLS_VERSION} && npm cache clean --force \
    && mkdir /data /srv/mesh && chown node:node /data /srv/mesh
USER node
WORKDIR /srv/mesh
# Downloaded now, so starting needs no network.
RUN firebase setup:emulators:firestore \
    && firebase setup:emulators:storage \
    && firebase setup:emulators:ui
COPY --chown=node:node firebase.docker.json firestore.rules firestore.indexes.json storage.rules healthcheck.mjs ./
# Users, flows and uploaded files are read from /data/export at the start and written back when
# the container is stopped (not when it is killed).
VOLUME /data
EXPOSE 4000 4400 4500 8080 9099 9150 9199
CMD ["firebase", "emulators:start", "--project", "demo-mesh", "--config", "firebase.docker.json", \
     "--import", "/data/export", "--export-on-exit", "/data/export"]
