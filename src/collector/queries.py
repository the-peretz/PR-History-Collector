PR_PAGE_QUERY = """
query($owner:String!, $name:String!, $cursor:String) {
  repository(owner:$owner, name:$name) {
    nameWithOwner
    pullRequests(first:10, after:$cursor, states: MERGED, orderBy:{field:UPDATED_AT, direction:DESC}) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        number title body state mergedAt createdAt updatedAt
        author { __typename login }
        reviewRequests(first:20) {
          nodes { requestedReviewer { __typename ... on User { login } ... on Team { name } } }
        }
        labels(first:20) { nodes { name } }
        files(first:100) { totalCount nodes { path additions deletions } }
        commits(first:100) { totalCount nodes { commit { message } } }
        reviewThreads(first:50) {
          totalCount
          nodes {
            isResolved
            comments(first:50) {
              totalCount
              nodes { author { __typename login } body path diffHunk line originalLine createdAt outdated }
            }
          }
        }
        reviews(first:50) { totalCount nodes { author { __typename login } state body } }
        comments(last:50) { totalCount nodes { author { __typename login } body createdAt } }
        closingIssuesReferences(first:20) { nodes { number title } }
        latestStatus: commits(last:1) {
          nodes { commit { statusCheckRollup { state } } }
        }
      }
    }
  }
}
"""
