package providers

import (
	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/internal/secret"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// supplied is the connections a test's registry is given.
func supplied(list ...connections.Connection) runtime.Connections {
	return runtime.NewConnections(list...)
}

// loginConnection is a connection that signs in with a username and password.
func loginConnection(provider runtime.ConnectionProvider, ref, url, username, password string) connections.Connection {
	return connections.Connection{Ref: ref, Provider: string(provider), Login: &connections.Login{URL: url, Username: username, Password: secret.New(password)}}
}

// apiTokenConnection is a connection that sends a token to the API at url.
func apiTokenConnection(provider runtime.ConnectionProvider, ref, url, token string) connections.Connection {
	return connections.Connection{Ref: ref, Provider: string(provider), APIToken: &connections.APIToken{URL: url, APIToken: secret.New(token)}}
}

// oauthConnection is a connection that exchanges a client's id and secret.
func oauthConnection(provider runtime.ConnectionProvider, ref, clientID, clientSecret string) connections.Connection {
	return connections.Connection{Ref: ref, Provider: string(provider), OAuthClient: &connections.OAuthClient{ClientID: clientID, ClientSecret: secret.New(clientSecret)}}
}

// githubAppConnection is a GitHub App's connection.
func githubAppConnection(ref, appID string) connections.Connection {
	return connections.Connection{Ref: ref, Provider: string(runtime.ConnectionProviderGitHubApp), GitHubApp: &connections.GitHubApp{AppID: appID, SigningKey: "synthetic"}}
}

// serviceAccountConnection is a 1Password service account's connection.
func serviceAccountConnection(ref, token string) connections.Connection {
	return connections.Connection{Ref: ref, Provider: string(runtime.ConnectionProviderOnePassword), ServiceAccount: &connections.ServiceAccount{APIToken: secret.New(token)}}
}

// sshConnection is an SSH transport that names no provider of its own.
func sshConnection(ref string, transport connections.SSHTransport) connections.Connection {
	return connections.Connection{Ref: ref, Provider: string(runtime.ConnectionProviderSSH), SSHTransport: &transport}
}

// managing is the connection with HQ allowed to change things through it.
func managing(connection connections.Connection) connections.Connection {
	connection.Manages = true
	return connection
}
